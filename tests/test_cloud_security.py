import hashlib
import hmac
import sys
import types

import pytest

from wattracker.cloud.security import (
    DEVICE_PAIRING_CODE_BITS,
    INSTALLATION_ID_BYTES,
    MAX_DEVICE_PAIRING_TTL_SECONDS,
    CredentialRegistry,
    DevicePairingBinding,
    DevicePairingRegistry,
    EnrollmentRegistry,
    MemorySecurityStateBackend,
    MIN_REPLAY_TTL_SECONDS,
    NonceReplayGuard,
    SecurityStateUnavailable,
    canonical_request,
    derive_installation_namespace,
    digest_body,
    generate_p256_keypair,
    generate_signing_keypair,
    new_installation_id,
    sign_request,
    sign_request_ecdsa_p256,
    sign_request_ed25519,
    format_pairing_code,
    generate_pairing_code,
    normalize_pairing_code,
    validate_public_key,
    verify_signature,
)
from wattracker.cloud.security import _PAIRING_ALPHABET, _PAIRING_SCOPE_GUARD_KIND


def _namespace(seed: bytes = b"installation") -> str:
    return derive_installation_namespace(
        b"server secret", (seed * INSTALLATION_ID_BYTES)[:INSTALLATION_ID_BYTES].hex()
    )


def _installation(seed: bytes = b"installation") -> str:
    return (seed * INSTALLATION_ID_BYTES)[:INSTALLATION_ID_BYTES].hex()


def _consume_pairing(registry, code, subject=None, *, now=None):
    binding = registry.peek(code, subject, now=now)
    if binding is None:
        return None
    return registry.consume_binding(binding, now=now)


def test_installation_ids_are_random_opaque_lowercase_hex():
    first = new_installation_id()
    second = new_installation_id()
    assert len(first) == INSTALLATION_ID_BYTES * 2
    assert len(second) == INSTALLATION_ID_BYTES * 2
    assert first.isascii() and first == first.lower()
    assert all(char in "0123456789abcdef" for char in first)
    assert first != second


def test_namespaces_are_separated_by_installation_id_and_secret():
    installation_a = bytes(range(INSTALLATION_ID_BYTES)).hex()
    installation_b = bytes(reversed(range(INSTALLATION_ID_BYTES))).hex()
    namespace_a = derive_installation_namespace(b"server secret", installation_a)
    namespace_b = derive_installation_namespace(b"server secret", installation_b)
    assert namespace_a != namespace_b
    assert namespace_a != derive_installation_namespace(b"other secret", installation_a)
    assert len(namespace_a) == 64
    with pytest.raises(ValueError):
        derive_installation_namespace(b"server secret", installation_a.upper())
    with pytest.raises(ValueError):
        derive_installation_namespace(b"server secret", "00" * 31)


def test_canonical_request_digest_and_signature_tamper_detection():
    body = b'{"watts":250}'
    namespace = _namespace()
    canonical = canonical_request(
        "post", "/cloud/sync", namespace, 1700000000, "nonce-1",
        digest_body(body), "request-1", revision="7",
    )
    assert digest_body(body) == hashlib.sha256(body).hexdigest()
    signature = sign_request(b"writer signing key", canonical)
    assert verify_signature(b"writer signing key", canonical, signature)
    assert not verify_signature(b"writer signing key", canonical + b"x", signature)
    assert not verify_signature(b"writer signing key", canonical, "0" + signature[1:])
    assert not verify_signature(b"different key", canonical, signature)


def test_canonical_request_uses_unambiguous_field_framing():
    namespace = _namespace()
    common = dict(
        method="POST", path="/x", namespace=namespace, timestamp=1,
        body_digest="0" * 64, idempotency_key="a",
    )
    assert canonical_request(nonce="bc", **common) != canonical_request(
        nonce="b", revision="c", **common
    )
    with pytest.raises(ValueError):
        invalid = dict(common)
        invalid["path"] = "relative"
        canonical_request(nonce="nonce", **invalid)


def test_nonce_replay_is_scoped_and_expires():
    namespace_a = _namespace(b"a" * INSTALLATION_ID_BYTES)
    namespace_b = _namespace(b"b" * INSTALLATION_ID_BYTES)
    guard = NonceReplayGuard(ttl_seconds=10)
    assert guard.check_and_record(namespace_a, "a" * 64, "same", now=100)
    assert not guard.check_and_record(namespace_a, "a" * 64, "same", now=101)
    assert guard.check_and_record(namespace_b, "a" * 64, "same", now=101)
    assert guard.check_and_record(namespace_a, "b" * 64, "same", now=101)
    assert guard.check_and_record(namespace_a, "a" * 64, "same", now=110)


def test_nonce_replay_capacity_is_bounded():
    guard = NonceReplayGuard(capacity=1, ttl_seconds=30)
    namespace = _namespace()
    assert guard.check_and_record(namespace, "a" * 64, "one", now=0)
    assert not guard.check_and_record(namespace, "a" * 64, "two", now=1)
    assert guard.check_and_record(namespace, "a" * 64, "two", now=30)


def test_nonce_replay_uses_server_time_and_survives_guard_restart():
    backend = MemorySecurityStateBackend()
    namespace = _namespace()
    credential = "a" * 64
    first = NonceReplayGuard(backend=backend, clock=lambda: 1_000)
    assert first._ttl >= MIN_REPLAY_TTL_SECONDS
    assert first.check_and_record(namespace, credential, "same", now=1_000)

    restarted = NonceReplayGuard(backend=backend, clock=lambda: 1_001)
    assert not restarted.check_and_record(namespace, credential, "same", now=1_001)
    assert restarted.check_and_record(namespace, credential, "same", now=1_600)


def test_invitations_expire_are_single_use_and_invalid_tokens_are_indistinguishable():
    registry = EnrollmentRegistry(b"server secret", invitation_ttl_seconds=10)
    installation_id = _installation()
    invitation = registry.create(installation_id, "local-scope", "subject", now=100)
    assert invitation.installation_id == installation_id
    assert invitation.expires_at == 110
    binding = registry.consume(invitation.token, subject="subject", now=100)
    assert binding is not None
    assert binding.namespace == _namespace()
    assert registry.consume(invitation.token, subject="subject", now=100) is None
    expired = registry.create(installation_id, "local-scope", "subject", now=100)
    assert registry.consume(expired.token, subject="subject", now=110) is None
    assert registry.consume("not-a-real-token", subject="subject", now=100) is None
    with pytest.raises(TypeError):
        registry.consume(invitation.token, public_key=b"public-key", subject="subject")


@pytest.mark.parametrize("use_backend", [False, True])
def test_subject_bound_invitation_requires_matching_subject_without_consuming(
    use_backend,
):
    backend = MemorySecurityStateBackend() if use_backend else None
    registry = EnrollmentRegistry(b"server secret", backend=backend)
    invitation = registry.create(
        _installation(), "local-scope", "subject", now=100
    )

    assert registry.consume(invitation.token, now=100) is None
    assert registry.consume(invitation.token, subject="wrong", now=100) is None
    binding = registry.consume(invitation.token, subject="subject", now=100)
    assert binding is not None
    assert registry.consume(invitation.token, subject="subject", now=100) is None


def test_invitation_token_is_opaque_and_registry_is_bounded():
    registry = EnrollmentRegistry(b"server secret", capacity=1)
    token = registry.create(_installation(), "scope").token
    assert len(token) >= 40
    with pytest.raises(RuntimeError):
        registry.create(_installation(b"other"), "scope")


def test_writer_enrollment_binding_lookup_revocation_and_resolution():
    credentials = CredentialRegistry(b"server secret")
    installation_id = _installation()
    credential = credentials.register_writer(
        installation_id, "user-scope", b"signing-key", b"subscription-key", "subject"
    )
    namespace = _namespace()
    assert credential.namespace == namespace
    assert credential.local_user_scope == "user-scope"
    assert credential.active and not credential.revoked
    assert credentials.lookup_writer(credential.credential_id) == credential
    assert credentials.get_writer(credential.credential_id) == credential
    assert credentials.resolve_writer(credential.credential_id, namespace) == credential
    assert credentials.resolve_writer("f" * 64, namespace) is None
    assert credentials.resolve_writer(credential.credential_id, _namespace(b"z" * 32)) is None
    assert credentials.revoke(credential.credential_id)
    revoked = credentials.lookup_writer(credential.credential_id)
    assert revoked is not None and revoked.revoked and not revoked.active
    assert credentials.resolve_writer(credential.credential_id, namespace) is None
    assert credentials.resolve_writer("f" * 64, namespace) is None


def test_writer_cannot_be_enrolled_from_a_forged_binding():
    enrollment = EnrollmentRegistry(b"server secret")
    credentials = CredentialRegistry(b"server secret", enrollment_registry=enrollment)
    namespace = _namespace()
    token = enrollment.create(_installation(), "scope").token
    binding = enrollment.consume(token)
    assert binding is not None
    forged = type(binding)(binding.namespace, binding.local_user_scope, binding.invitation_id, b"x" * 32)
    with pytest.raises(ValueError):
        credentials.enroll_writer(forged)


def test_reader_context_tokens_bind_scope_expire_and_revoke():
    credentials = CredentialRegistry(b"server secret")
    installation_id = _installation()
    token, context = credentials.issue_reader_context(
        installation_id, "scope", "subject", ttl_seconds=10, now=100
    )
    assert credentials.read_context_token(token, now=100) == context
    assert credentials.resolve_reader(token, subject="other") is None
    assert credentials.read_context_token(token, namespace=_namespace(b"q" * 32), now=100) is None
    assert credentials.read_context_token(token, local_user_scope="other", now=100) is None
    assert credentials.read_context_token(token, now=110) is None

    token, context = credentials.issue_reader_context(installation_id, "scope", "subject")
    assert credentials.lookup_reader(context.context_id) == context
    assert credentials.revoke_reader(context.context_id)
    revoked = credentials.lookup_reader(context.context_id)
    assert revoked is not None and revoked.revoked and not revoked.active
    assert credentials.resolve_reader(token) is None
    assert credentials.resolve_reader("not-a-real-token") is None


def test_credentials_and_contexts_use_opaque_ids():
    credentials = CredentialRegistry(b"server secret")
    writer = credentials.register_writer(
        _installation(), "scope", b"signing", b"subscription"
    )
    token, context = credentials.issue_reader_context(_installation(), "scope")
    assert writer is not None
    assert len(writer.credential_id) == 64
    assert len(context.context_id) == 64
    assert token not in repr(context)
    assert token not in repr(writer)
    assert hmac.compare_digest(writer.credential_id, writer.credential_id)


def test_shared_backend_survives_registry_restart_and_propagates_revocation():
    backend = MemorySecurityStateBackend()
    first_enrollments = EnrollmentRegistry(b"server secret", backend=backend)
    invitation = first_enrollments.create(
        _installation(), "scope", "subject", now=100
    )

    restarted_enrollments = EnrollmentRegistry(b"server secret", backend=backend)
    assert restarted_enrollments.consume(invitation.token, now=101) is None
    binding = restarted_enrollments.consume(
        invitation.token, subject="subject", now=101
    )
    assert binding is not None
    assert restarted_enrollments.consume(invitation.token, now=101) is None

    first_credentials = CredentialRegistry(b"server secret", backend=backend)
    writer = first_credentials.enroll_writer(
        binding,
        signing_key=b"p" * 32,
        subscription_key=b"subscription-secret",
        enrollment_registry=restarted_enrollments,
    )
    reader_token, reader = first_credentials.issue_reader_context_for_scope(
        writer.namespace, writer.local_user_scope, "subject", now=101
    )

    restarted_credentials = CredentialRegistry(b"server secret", backend=backend)
    loaded = restarted_credentials.authenticate_writer(
        writer.credential_id, b"subscription-secret"
    )
    assert loaded is not None
    assert loaded.verification_key == b"p" * 32
    assert loaded.subscription_key == b""
    assert restarted_credentials.resolve_reader(reader_token, now=102) == reader

    assert restarted_credentials.revoke_writer(writer.credential_id)
    assert first_credentials.resolve_writer(writer.credential_id) is None
    assert restarted_credentials.revoke_reader(reader.context_id)
    assert first_credentials.resolve_reader(reader_token, now=102) is None


def test_writer_rows_use_opaque_handles_and_validate_legacy_credential_ids():
    backend = MemorySecurityStateBackend()
    first = CredentialRegistry(b"server secret", backend=backend)
    writer = first.register_writer(
        _installation(), "scope", b"signing", b"subscription"
    )
    row_key = first._credential_digest(writer.credential_id).hex()
    persisted = backend.read("writer", row_key)
    assert persisted is not None
    assert "credential_id" not in persisted

    legacy = dict(persisted)
    legacy["credential_id"] = writer.credential_id
    backend.write("writer", row_key, legacy)

    restarted = CredentialRegistry(b"server secret", backend=backend)
    assert restarted.authenticate_writer(
        writer.credential_id, b"subscription"
    ) is not None
    listed = restarted.list_writers()
    assert [item.credential_id for item in listed] == [row_key]
    assert restarted.revoke_writer_and_devices(row_key)
    persisted = backend.read("writer", row_key)
    assert persisted is not None
    assert "credential_id" not in persisted
    assert restarted.authenticate_writer(
        writer.credential_id, b"subscription"
    ) is None


def test_writer_rows_with_mismatched_legacy_credential_id_fail_closed():
    backend = MemorySecurityStateBackend()
    first = CredentialRegistry(b"server secret", backend=backend)
    writer = first.register_writer(
        _installation(), "scope", b"signing", b"subscription"
    )
    row_key = first._credential_digest(writer.credential_id).hex()
    persisted = backend.read("writer", row_key)
    assert persisted is not None
    persisted["credential_id"] = "f" * 64
    backend.write("writer", row_key, persisted)

    restarted = CredentialRegistry(b"server secret", backend=backend)
    assert restarted.authenticate_writer(
        writer.credential_id, b"subscription"
    ) is None
    assert restarted.list_writers() == ()
    assert not restarted.revoke_writer_and_devices(row_key)


def test_legacy_revoke_is_idempotent_when_row_is_revoked_during_update():
    backend = MemorySecurityStateBackend()
    first = CredentialRegistry(b"server secret", backend=backend)
    writer = first.register_writer(
        _installation(), "scope", b"signing", b"subscription"
    )
    row_key = first._credential_digest(writer.credential_id).hex()
    persisted = backend.read("writer", row_key)
    assert persisted is not None
    persisted["credential_id"] = writer.credential_id
    backend.write("writer", row_key, persisted)

    restarted = CredentialRegistry(b"server secret", backend=backend)
    update = backend.update
    raced = False

    def revoke_before_transform(kind, key, transform):
        nonlocal raced
        if kind == "writer" and not raced:
            raced = True
            update(
                kind,
                key,
                lambda value: {
                    **{
                        field: item
                        for field, item in value.items()
                        if field != "credential_id"
                    },
                    "active": False,
                    "revoked": True,
                },
            )
        return update(kind, key, transform)

    restarted._backend.update = revoke_before_transform
    assert restarted.revoke_writer_and_devices(row_key)
    assert raced
    revoked = backend.read("writer", row_key)
    assert revoked is not None
    assert revoked["active"] is False
    assert revoked["revoked"] is True


def test_ed25519_credential_rejects_public_key_hmac_downgrade():
    canonical = b"signed request"
    public_key = b"p" * 32
    forged = sign_request(public_key, canonical)
    assert not verify_signature(
        public_key, canonical, forged, algorithm="ed25519"
    )


# ---------------------------------------------------------------------------
# Signature algorithms
#
# Ed25519 and raw P-256 signatures are both exactly 128 hexadecimal
# characters.  Length therefore proves nothing, and every case below depends
# on the algorithm coming from stored credential state rather than the wire.
# ---------------------------------------------------------------------------


def _p256_keypair():
    pytest.importorskip("cryptography")
    return generate_p256_keypair()


def test_p256_public_keys_are_uncompressed_sec1_points():
    private_key, public_key = _p256_keypair()
    assert len(private_key) == 32
    assert len(public_key) == 65
    assert public_key[0] == 0x04


def test_p256_signatures_are_raw_r_s_and_detect_tampering():
    private_key, public_key = _p256_keypair()
    canonical = canonical_request(
        "POST", "/api/v1/context/refresh", _namespace(), 1700000000, "nonce-1",
        digest_body(b""), "context-refresh",
    )
    signature = sign_request_ecdsa_p256(private_key, canonical)
    assert len(signature) == 128
    assert all(char in "0123456789abcdef" for char in signature)
    assert verify_signature(
        public_key, canonical, signature, algorithm="ecdsa-p256-sha256"
    )
    assert not verify_signature(
        public_key, canonical + b"x", signature, algorithm="ecdsa-p256-sha256"
    )
    flipped = ("1" if signature[0] == "0" else "0") + signature[1:]
    assert not verify_signature(
        public_key, canonical, flipped, algorithm="ecdsa-p256-sha256"
    )
    _other_private, other_public = _p256_keypair()
    assert not verify_signature(
        other_public, canonical, signature, algorithm="ecdsa-p256-sha256"
    )


def test_p256_verification_rejects_der_and_out_of_range_scalars():
    # There is deliberately no DER parser at this boundary: a well-formed DER
    # signature is simply not 128 hexadecimal characters and is refused on
    # shape alone, before any ASN.1 is looked at.
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    private_key, public_key = _p256_keypair()
    canonical = b"signed request"
    signature = sign_request_ecdsa_p256(private_key, canonical)
    der = ec.derive_private_key(
        int.from_bytes(private_key, "big"), ec.SECP256R1()
    ).sign(canonical, ec.ECDSA(hashes.SHA256()))
    assert not verify_signature(
        public_key, canonical, der.hex(), algorithm="ecdsa-p256-sha256"
    )
    order = "ffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551"
    for bad in (
        "0" * 128,                                 # r = s = 0
        "0" * 64 + signature[64:],                 # r = 0
        signature[:64] + "0" * 64,                 # s = 0
        order + signature[64:],                    # r = n
        signature[:64] + order,                    # s = n
        signature[:127],                           # too short
        signature + "0",                           # too long
        signature.upper(),                         # not lowercase hex
        "",                                        # empty
    ):
        assert not verify_signature(
            public_key, canonical, bad, algorithm="ecdsa-p256-sha256"
        )


def test_stored_algorithm_cannot_be_downgraded_between_the_three_schemes():
    pytest.importorskip("cryptography")
    canonical = b"signed request"
    p256_private, p256_public = _p256_keypair()
    ed_private, ed_public = generate_signing_keypair()
    p256_signature = sign_request_ecdsa_p256(p256_private, canonical)
    ed_signature = sign_request_ed25519(ed_private, canonical)

    # Each credential verifies only under its own stored algorithm.
    assert verify_signature(p256_public, canonical, p256_signature,
                            algorithm="ecdsa-p256-sha256")
    assert verify_signature(ed_public, canonical, ed_signature,
                            algorithm="ed25519")

    # Ed25519 credential presented as P-256, and the reverse.  Both signatures
    # are 128 hex characters, so only the stored algorithm separates them.
    assert not verify_signature(ed_public, canonical, ed_signature,
                                algorithm="ecdsa-p256-sha256")
    assert not verify_signature(p256_public, canonical, p256_signature,
                                algorithm="ed25519")
    assert not verify_signature(ed_public, canonical, p256_signature,
                                algorithm="ed25519")
    assert not verify_signature(p256_public, canonical, ed_signature,
                                algorithm="ecdsa-p256-sha256")

    # Neither public key may be re-used as an HMAC secret, in either direction.
    assert not verify_signature(p256_public, canonical,
                                sign_request(p256_public, canonical),
                                algorithm="ecdsa-p256-sha256")
    assert not verify_signature(ed_public, canonical,
                                sign_request(ed_public, canonical),
                                algorithm="ed25519")
    assert not verify_signature(p256_public, canonical, p256_signature,
                                algorithm="hmac-sha256")
    assert not verify_signature(ed_public, canonical, ed_signature,
                                algorithm="hmac-sha256")

    # An HMAC credential is not verifiable as either public-key scheme.
    hmac_signature = sign_request(b"shared secret", canonical)
    assert verify_signature(b"shared secret", canonical, hmac_signature,
                            algorithm="hmac-sha256")
    assert not verify_signature(b"shared secret", canonical, hmac_signature,
                                algorithm="ed25519")
    assert not verify_signature(b"shared secret", canonical, hmac_signature,
                                algorithm="ecdsa-p256-sha256")

    # An unrecognized or empty algorithm never verifies.
    assert not verify_signature(ed_public, canonical, ed_signature,
                                algorithm="ecdsa-p384-sha384")
    assert not verify_signature(ed_public, canonical, ed_signature, algorithm="")


def test_public_key_validation_binds_encoding_to_the_stored_algorithm():
    pytest.importorskip("cryptography")
    _p256_private, p256_public = _p256_keypair()
    _ed_private, ed_public = generate_signing_keypair()
    assert validate_public_key("ed25519", ed_public) == ed_public
    assert validate_public_key("ecdsa-p256-sha256", p256_public) == p256_public
    with pytest.raises(ValueError):
        validate_public_key("ed25519", p256_public)
    with pytest.raises(ValueError):
        validate_public_key("ecdsa-p256-sha256", ed_public)
    with pytest.raises(ValueError):
        # Compressed SEC1 is a valid encoding but is deliberately not accepted;
        # one encoding keeps the parser at the boundary trivial.
        validate_public_key("ecdsa-p256-sha256", b"\x02" + p256_public[1:33])
    with pytest.raises(ValueError):
        # Right length and prefix, but not a point on the curve.
        validate_public_key("ecdsa-p256-sha256", b"\x04" + b"\xff" * 64)
    with pytest.raises(ValueError):
        validate_public_key("ecdsa-p384-sha384", p256_public)


# ---------------------------------------------------------------------------
# Device credentials
# ---------------------------------------------------------------------------


def test_device_credential_binds_scope_capabilities_and_algorithm():
    credentials = CredentialRegistry(b"server secret")
    device = credentials.register_device(
        _installation(), "rider-scope", b"p" * 32, subject="subject"
    )
    assert device.namespace == _namespace()
    assert device.local_user_scope == "rider-scope"
    assert device.signature_algorithm == "ed25519"
    assert device.capabilities == frozenset({"read"})
    assert device.has_capability("read")
    assert not device.has_capability("write")
    assert len(device.credential_id) == 64
    assert device.subscription_key and device.subscription_key.decode("ascii")
    # Neither the public key nor the one-time secret appears in repr.
    assert device.subscription_key.decode("ascii") not in repr(device)
    assert device.credential_id not in repr(device)


def test_device_credential_capabilities_are_data_not_a_hardcoded_default():
    credentials = CredentialRegistry(b"server secret")
    granted = credentials.register_device(
        _installation(), "rider-scope", b"p" * 32, capabilities=("read", "write")
    )
    assert granted.capabilities == frozenset({"read", "write"})
    assert granted.has_capability("write")
    for invalid in ((), ("",), ("READ",), ("read write",), (1,), "read",
                    tuple(f"cap{index}" for index in range(17))):
        with pytest.raises(ValueError):
            credentials.register_device(
                _installation(), "rider-scope", b"p" * 32, capabilities=invalid
            )


def test_device_credential_refuses_symmetric_and_mismatched_keys():
    credentials = CredentialRegistry(b"server secret")
    with pytest.raises(ValueError):
        # A device's private half lives in hardware; a shared secret the
        # server could also sign with is never a device verification key.
        credentials.register_device(
            _installation(), "scope", b"shared secret",
            signature_algorithm="hmac-sha256",
        )
    with pytest.raises(ValueError):
        credentials.register_device(_installation(), "scope", b"p" * 31)
    with pytest.raises(ValueError):
        credentials.register_device(
            _installation(), "scope", b"p" * 32,
            signature_algorithm="ecdsa-p256-sha256",
        )


def test_device_lookup_resolution_namespace_binding_and_revocation():
    credentials = CredentialRegistry(b"server secret")
    device = credentials.register_device(_installation(), "scope", b"p" * 32)
    namespace = _namespace()
    assert credentials.lookup_device(device.credential_id) == device
    assert credentials.resolve_device(device.credential_id, namespace) == device
    # A device is invisible outside the namespace it was paired into.
    assert credentials.resolve_device(
        device.credential_id, _namespace(b"z" * 32)
    ) is None
    # Unknown identifiers resolve exactly as revoked ones do: to None.
    assert credentials.resolve_device("f" * 64) is None
    assert credentials.resolve_device("not-an-id") is None
    assert credentials.lookup_device("f" * 64) is None
    assert credentials.revoke_device(device.credential_id)
    assert not credentials.revoke_device(device.credential_id)
    assert credentials.resolve_device(device.credential_id) is None
    assert credentials.resolve_device("f" * 64) is None
    revoked = credentials.lookup_device(device.credential_id)
    assert revoked is not None and revoked.revoked and not revoked.active
    # Devices and writers are separate registries and never cross-resolve.
    writer = credentials.register_writer(
        _installation(), "scope", b"signing", b"subscription"
    )
    assert credentials.resolve_device(writer.credential_id) is None
    assert credentials.resolve_writer(device.credential_id) is None


def test_device_subscription_key_is_server_generated_and_compared_by_digest():
    credentials = CredentialRegistry(b"server secret")
    device = credentials.register_device(_installation(), "scope", b"p" * 32)
    subscription = device.subscription_key.decode("ascii")
    assert credentials.authenticate_device(
        device.credential_id, subscription
    ) == device
    assert credentials.authenticate_device(device.credential_id, "wrong") is None
    assert credentials.authenticate_device(device.credential_id, "") is None
    assert credentials.authenticate_device("f" * 64, subscription) is None
    credentials.revoke_device(device.credential_id)
    assert credentials.authenticate_device(device.credential_id, subscription) is None


def test_device_credentials_survive_restart_and_propagate_revocation():
    backend = MemorySecurityStateBackend()
    first = CredentialRegistry(b"server secret", backend=backend)
    device = first.register_device(
        _installation(), "scope", b"p" * 32, capabilities=("read",), subject="subject"
    )
    subscription = device.subscription_key.decode("ascii")

    restarted = CredentialRegistry(b"server secret", backend=backend)
    loaded = restarted.authenticate_device(device.credential_id, subscription)
    assert loaded is not None
    assert loaded.verification_key == b"p" * 32
    assert loaded.capabilities == frozenset({"read"})
    assert loaded.subject == "subject"
    # Only the verifier is persisted; the one-time secret is not recoverable.
    assert loaded.subscription_key == b""

    assert restarted.revoke_device(device.credential_id)
    assert first.resolve_device(device.credential_id) is None


def test_persisted_device_without_capabilities_is_rejected_not_defaulted():
    backend = MemorySecurityStateBackend()
    credentials = CredentialRegistry(b"server secret", backend=backend)
    device = credentials.register_device(_installation(), "scope", b"p" * 32)
    digest = hashlib.sha256(device.credential_id.encode("utf-8")).digest()
    stored = backend.read("device", digest.hex())
    assert stored is not None
    del stored["capabilities"]
    backend.write("device", digest.hex(), stored)
    reloaded = CredentialRegistry(b"server secret", backend=backend)
    assert reloaded.resolve_device(device.credential_id) is None


# ---------------------------------------------------------------------------
# Desktop-minted device pairing codes (#152)
# ---------------------------------------------------------------------------


def test_pairing_codes_are_single_use_expire_and_are_indistinguishable():
    registry = DevicePairingRegistry(b"server secret", ttl_seconds=900, clock=lambda: 100)
    minted = registry.create(_namespace(), "local-scope", subject="subject", now=100)
    assert minted.expires_at == 1_000

    binding = _consume_pairing(registry, minted.code, "subject", now=500)
    assert binding is not None
    assert binding.namespace == _namespace()
    assert binding.local_user_scope == "local-scope"

    # Consumed, expired, and never-issued are the same observable outcome.
    consumed = _consume_pairing(registry, minted.code, "subject", now=500)
    expired_code = registry.create(_namespace(), "local-scope", subject="subject", now=100)
    expired = _consume_pairing(registry, expired_code.code, "subject", now=1_000)
    unknown = _consume_pairing(registry, generate_pairing_code(), "subject", now=500)
    malformed = _consume_pairing(registry, "not-a-pairing-code", "subject", now=500)
    assert consumed is expired is unknown is malformed is None


def test_pairing_code_is_bound_to_the_minting_scope_and_subject():
    registry = DevicePairingRegistry(b"server secret", clock=lambda: 100)
    minted = registry.create(_namespace(b"rider-a"), "scope-a", subject="rider-a")

    # A different verified subject cannot redeem it -- and does not burn it,
    # so the rider who mistypes an account does not lose the code.
    assert _consume_pairing(registry, minted.code, "rider-b") is None
    assert _consume_pairing(registry, minted.code, None) is None
    binding = _consume_pairing(registry, minted.code, "rider-a")
    assert binding is not None
    assert binding.namespace == _namespace(b"rider-a")
    assert binding.namespace != _namespace(b"rider-b")


def test_pairing_binding_cannot_be_forged_or_redirected():
    registry = DevicePairingRegistry(b"server secret", clock=lambda: 100)
    credentials = CredentialRegistry(b"server secret", pairing_registry=registry)
    writer = credentials.register_writer(
        _installation(b"rider-a"), "scope-a", b"w" * 32, b"s" * 32
    )
    # A raw 32-byte Ed25519 key: this test is about the binding proof, so it
    # must run whether or not the optional crypto extra is installed.
    public_key = b"k" * 32
    minted = registry.create(writer.namespace, "scope-a")
    binding = _consume_pairing(registry, minted.code)
    assert binding is not None
    assert registry.verify_binding(binding)

    # A hand-assembled binding naming somebody else's namespace has no proof.
    forged = DevicePairingBinding(
        _namespace(b"rider-b"), "scope-a", binding.pairing_id, b"forged-proof"
    )
    assert not registry.verify_binding(forged)
    with pytest.raises(ValueError):
        credentials._pair_device_binding(forged, public_key)

    # Reusing a real proof under a swapped namespace fails the same way: the
    # namespace is inside the HMAC.
    redirected = DevicePairingBinding(
        _namespace(b"rider-b"), "scope-a", binding.pairing_id, binding._proof
    )
    assert not registry.verify_binding(redirected)
    with pytest.raises(ValueError):
        credentials._pair_device_binding(redirected, public_key)

    device = credentials._pair_device_binding(binding, public_key)
    assert device.namespace == writer.namespace
    assert device.local_user_scope == "scope-a"
    assert device.capabilities == frozenset({"read"})


@pytest.mark.parametrize("shared", [False, True])
def test_consumed_pairing_binding_cannot_outlive_its_revoked_owner(shared):
    backend = MemorySecurityStateBackend() if shared else None
    registry = DevicePairingRegistry(
        b"server secret", backend=backend, clock=lambda: 100
    )
    credentials = CredentialRegistry(
        b"server secret", pairing_registry=registry, backend=backend
    )
    writer = credentials.register_writer(
        _installation(b"owner"), "scope", b"w" * 32, b"s" * 32
    )
    minted = registry.create(writer.namespace, writer.local_user_scope)
    binding = _consume_pairing(registry, minted.code)
    assert binding is not None

    assert credentials.revoke_writer_and_devices(writer.credential_id)
    with pytest.raises(ValueError, match="pairing owner is revoked"):
        credentials._pair_device_binding(binding, b"k" * 32)


def test_pairing_ttl_is_capped_at_fifteen_minutes():
    # The brute-force argument for a 60-bit code is stated against a bounded
    # window, so no caller may widen it.
    with pytest.raises(ValueError):
        DevicePairingRegistry(b"server secret", ttl_seconds=901)
    registry = DevicePairingRegistry(b"server secret", ttl_seconds=900)
    assert registry.ttl_seconds == MAX_DEVICE_PAIRING_TTL_SECONDS
    with pytest.raises(ValueError):
        registry.create(_namespace(), "scope", ttl_seconds=86_400)
    with pytest.raises(ValueError):
        registry.create(_namespace(), "scope", ttl_seconds=0)


def test_pairing_code_shape_normalization_and_entropy():
    """The code must survive being typed, and survive being guessed.

    Entropy budget, spelled out because the number is the control:

    * alphabet: Crockford Base32, 32 symbols -> 5 bits per symbol
    * length: 12 symbols -> 60 bits -> 2**60 == 1.15e18 codes
    * TTL ceiling: 900 s
    * The deployment has no provider per-key quota in front of this route; the
      60-bit code and hard 900-second TTL are therefore the security bound.

    The probability calculations below are illustrative entropy checks, not a
    claim about a gateway policy: even 900 guesses against one code are only
    900 / 2**60 = 7.8e-16, and a much richer 1000-key attacker remains below
    2**-32.
    """

    assert len(set(_PAIRING_ALPHABET)) == 32
    assert not set("ILOU") & set(_PAIRING_ALPHABET)
    assert DEVICE_PAIRING_CODE_BITS == 60

    codes = [generate_pairing_code() for _ in range(500)]
    assert len(set(codes)) == 500
    for code in codes:
        assert len(code) == 14 and code.count("-") == 2
        canonical = normalize_pairing_code(code)
        assert canonical is not None and len(canonical) == 12
        assert set(canonical) <= set(_PAIRING_ALPHABET)
        # QR alphanumeric mode covers 0-9, A-Z and '-', so the display form
        # encodes without falling back to byte mode.
        assert set(code) <= set("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-")

    guesses_per_key = int(MAX_DEVICE_PAIRING_TTL_SECONDS / 60) * 60
    assert guesses_per_key == 900 and guesses_per_key <= 1_000
    assert guesses_per_key / 2 ** DEVICE_PAIRING_CODE_BITS < 2 ** -32
    assert (1_000 * guesses_per_key) / 2 ** DEVICE_PAIRING_CODE_BITS < 2 ** -32

    # Typing tolerance: case, grouping, spaces, and the Crockford I/L/O folds
    # all reach the same code.  Nothing else does.
    canonical = normalize_pairing_code("ABCD-EFGH-JKMN")
    assert normalize_pairing_code("abcd efgh jkmn") == canonical
    assert normalize_pairing_code("ABCDEFGHJKMN") == canonical
    assert normalize_pairing_code("0LOI") is None  # folds, but too short
    assert normalize_pairing_code("0110-EFGH-JKMN") == normalize_pairing_code(
        "OIIO-EFGH-JKMN"
    )
    assert normalize_pairing_code("UUUU-EFGH-JKMN") is None
    assert normalize_pairing_code("ABCD-EFGH-JKM") is None
    assert normalize_pairing_code("ABCD-EFGH-JKMNP") is None
    assert normalize_pairing_code("ABCD-EFGH-JK.N") is None
    assert normalize_pairing_code(None) is None
    assert normalize_pairing_code(b"ABCDEFGHJKMN") is None
    assert normalize_pairing_code("A" * 65) is None

    assert format_pairing_code("abcdefghjkmn") == "ABCD-EFGH-JKMN"
    with pytest.raises(ValueError):
        format_pairing_code("nope")


def test_pairing_codes_and_enrollment_invitations_are_separate_token_spaces():
    """An enrollment token buys a writer; a pairing code must not.

    The two registries share their one-time semantics but never a token
    space, so neither can be made to spend the other's secret.
    """

    backend = MemorySecurityStateBackend()
    enrollments = EnrollmentRegistry(b"server secret", backend=backend)
    pairings = DevicePairingRegistry(b"server secret", backend=backend)
    invitation = enrollments.create(_installation(), "scope")
    minted = pairings.create(_namespace(), "scope")

    assert _consume_pairing(pairings, invitation.token) is None
    # Both the display form and the canonical form: the enrollment registry
    # digests what it is handed, so the separation has to hold for either.
    assert enrollments.consume(minted.code) is None
    assert enrollments.consume(normalize_pairing_code(minted.code)) is None
    # Each still works in its own registry afterwards.
    assert enrollments.consume(invitation.token) is not None
    assert _consume_pairing(pairings, minted.code) is not None


def test_pairing_codes_survive_a_restart_and_stay_single_use():
    backend = MemorySecurityStateBackend()
    minted = DevicePairingRegistry(
        b"server secret", backend=backend, clock=lambda: 100
    ).create(_namespace(), "scope", subject="rider")
    restarted = DevicePairingRegistry(
        b"server secret", backend=backend, clock=lambda: 200
    )
    assert _consume_pairing(restarted, minted.code, "rider") is not None
    again = DevicePairingRegistry(b"server secret", backend=backend, clock=lambda: 300)
    assert _consume_pairing(again, minted.code, "rider") is None
    stale = DevicePairingRegistry(
        b"server secret", backend=backend, clock=lambda: 100
    ).create(_namespace(), "scope", subject="rider")
    expired = DevicePairingRegistry(
        b"server secret", backend=backend, clock=lambda: 1_000
    )
    assert _consume_pairing(expired, stale.code, "rider") is None


# ---------------------------------------------------------------------------
# The expired-row sweep (#153)
#
# `CloudAuth` holds reader contexts, their index, invitations, pairing codes
# and replay claims -- all of which accumulate -- in the same table as the
# budget kill switch and the daily quota counters, which must never be
# removed.  An absent kill-switch row reads as ENABLED, so deleting one
# re-enables spending on a deployment somebody deliberately killed, with no
# error and no log.
# ---------------------------------------------------------------------------

import json as _json

from wattracker.cloud.limits import (
    KILL_SWITCH_KEY,
    KILL_SWITCH_RECORD_KIND,
    QUOTA_RECORD_KIND,
    disable_public_api,
    read_kill_switch,
)
from wattracker.cloud.security import (
    AzureTableSecurityStateBackend,
    DEVICE_SEEN_RECORD_KIND,
    ExpiredRecordSweeper,
    NEVER_SWEEP_RECORD_KINDS,
    SWEEPABLE_RECORD_KINDS,
)


class _SweepClock:
    def __init__(self, value: float) -> None:
        self.value = float(value)

    def __call__(self) -> float:
        return self.value


class _DurableMemoryBackend(MemorySecurityStateBackend):
    """A shared-process backend that claims durability.

    The kill switch refuses a non-durable one at construction, deliberately:
    a process-local switch in a scale-to-zero deployment re-enables itself.
    """

    durable = True


def _expiring(backend, kind, seed, expires_at, **extra):
    key = hashlib.sha256(seed).hexdigest()
    backend.write(kind, key, {"expires_at": float(expires_at), **extra})
    return key


def test_the_sweep_never_removes_the_kill_switch_row():
    """Throw the switch, sweep, and read it back: still disabled.

    Asserted on ``read_kill_switch``, not on the row's presence, because the
    row's presence is not what a deployment depends on -- the *reading* is.
    An absent row reads as enabled, so a sweep that deleted it would leave
    every later request admitted while the operator believes spending is
    stopped.
    """

    clock = _SweepClock(100_000.0)
    backend = _DurableMemoryBackend()
    disable_public_api(backend, reason="budget-100")
    assert read_kill_switch(backend).public_enabled is False

    # Plenty for the sweep to actually do, so this is not a no-op pass.
    for index in range(5):
        _expiring(backend, "context", b"ctx-%d" % index, clock.value - 10_000)
        _expiring(backend, "nonce", b"nonce-%d" % index, clock.value - 10_000)

    swept = ExpiredRecordSweeper(backend, clock=clock).sweep()
    assert swept == 10

    state = read_kill_switch(backend)
    assert state.public_enabled is False
    assert state.writes_enabled is False
    assert state.reason == "budget-100"


def test_a_kill_switch_row_that_looks_expired_is_still_never_swept():
    """Kind is the test, not the payload.

    The real kill-switch payload has no ``expires_at``, so an expiry test
    alone would already miss it.  That is not what protects it: a row is
    reached only because its *kind* is on the allowlist.  Writing an expiry
    into the row proves the difference.
    """

    clock = _SweepClock(100_000.0)
    backend = _DurableMemoryBackend()
    disable_public_api(backend, reason="budget-100")
    poisoned = dict(backend.read(KILL_SWITCH_RECORD_KIND, KILL_SWITCH_KEY))
    poisoned["expires_at"] = clock.value - 100_000
    backend.write(KILL_SWITCH_RECORD_KIND, KILL_SWITCH_KEY, poisoned)

    ExpiredRecordSweeper(backend, clock=clock).sweep()

    assert read_kill_switch(backend).public_enabled is False


def test_the_sweep_leaves_counters_credentials_and_live_rows_alone():
    pytest.importorskip("cryptography")
    clock = _SweepClock(100_000.0)
    backend = MemorySecurityStateBackend()
    registry = CredentialRegistry(
        b"server secret", backend=backend, clock=clock
    )
    namespace = _namespace()
    writer = registry.register_writer(
        new_installation_id(), "scope", b"w" * 32, b"s" * 32
    )
    _private, public_key = generate_signing_keypair()
    device = registry.register_device_for_scope(
        namespace, "scope", public_key, label="phone"
    )
    backend.charge_counter(
        QUOTA_RECORD_KIND, hashlib.sha256(b"counter").hexdigest(),
        day="2026-08-31", amount=5, ceiling=100,
        expires_at=clock.value - 50_000, now=clock.value,
    )
    registry.record_device_seen(device.credential_id)
    live = _expiring(backend, "context", b"live", clock.value + 10_000)
    stale = _expiring(backend, "context", b"stale", clock.value - 10_000)
    # Inside the grace window: expired, but not yet by enough.
    recent = _expiring(backend, "context", b"recent", clock.value - 10)

    assert ExpiredRecordSweeper(backend, clock=clock).sweep() == 1

    assert backend.read("context", stale) is None
    assert backend.read("context", live) is not None
    assert backend.read("context", recent) is not None
    assert registry.resolve_writer(writer.credential_id) is not None
    assert registry.resolve_device(device.credential_id) is not None
    assert registry.device_last_seen(device.credential_id) == clock.value
    assert backend.read(
        QUOTA_RECORD_KIND, hashlib.sha256(b"counter").hexdigest()
    )["value"] == 5


def test_the_sweep_leaves_a_row_it_cannot_read_where_it_is():
    """A row nobody can parse is not a row anybody may delete."""

    clock = _SweepClock(100_000.0)
    backend = MemorySecurityStateBackend()
    key = hashlib.sha256(b"corrupt").hexdigest()
    backend.write("context", key, {"expires_at": "not-a-number"})
    other = hashlib.sha256(b"no-expiry").hexdigest()
    backend.write("context", other, {"token_digest": "00"})
    boolean = hashlib.sha256(b"boolean").hexdigest()
    backend.write("context", boolean, {"expires_at": True})

    assert ExpiredRecordSweeper(backend, clock=clock).sweep() == 0
    assert backend.read("context", key) is not None
    assert backend.read("context", other) is not None
    assert backend.read("context", boolean) is not None


def test_a_sweeper_cannot_be_pointed_at_a_protected_record_kind():
    backend = MemorySecurityStateBackend()
    for kind in sorted(NEVER_SWEEP_RECORD_KINDS):
        with pytest.raises(ValueError):
            ExpiredRecordSweeper(backend, kinds={kind})
    with pytest.raises(ValueError):
        ExpiredRecordSweeper(backend, kinds={"context", KILL_SWITCH_RECORD_KIND})
    with pytest.raises(ValueError):
        ExpiredRecordSweeper(backend, kinds=set())
    with pytest.raises(ValueError):
        ExpiredRecordSweeper(backend, kinds={"something-else"})


def test_the_protected_kinds_are_the_ones_limits_actually_writes():
    """The exclusion is spelled literally in ``security``; this links it.

    ``limits`` imports ``security``, so the constants cannot be imported the
    other way round.  A rename on either side has to fail somewhere, and this
    is where.
    """

    assert KILL_SWITCH_RECORD_KIND in NEVER_SWEEP_RECORD_KINDS
    assert QUOTA_RECORD_KIND in NEVER_SWEEP_RECORD_KINDS
    assert DEVICE_SEEN_RECORD_KIND in NEVER_SWEEP_RECORD_KINDS
    assert not (SWEEPABLE_RECORD_KINDS & NEVER_SWEEP_RECORD_KINDS)


def test_maybe_sweep_runs_once_per_interval_and_swallows_failure():
    clock = _SweepClock(100_000.0)
    backend = MemorySecurityStateBackend()
    _expiring(backend, "context", b"one", clock.value - 10_000)
    sweeper = ExpiredRecordSweeper(backend, clock=clock, interval_seconds=3_600)
    assert sweeper.maybe_sweep() == 1
    _expiring(backend, "context", b"two", clock.value - 10_000)
    assert sweeper.maybe_sweep() == 0
    clock.value += 3_601
    assert sweeper.maybe_sweep() == 1

    class _Broken(MemorySecurityStateBackend):
        def iter_records(self, kind, *, limit):
            raise RuntimeError("table unavailable")

    broken = ExpiredRecordSweeper(_Broken(), clock=clock)
    assert broken.maybe_sweep() == 0


# ---------------------------------------------------------------------------
# The Azure row shape the sweep depends on
# ---------------------------------------------------------------------------


class _RangeTable:
    """An Azure table stand-in that honours the RowKey range a scan uses."""

    def __init__(self) -> None:
        self.entities: dict = {}
        self.deleted: list = []

    def create_entity(self, entity):
        key = (entity["PartitionKey"], entity["RowKey"])
        if key in self.entities:
            raise _SweepStorageError(409)
        self.entities[key] = dict(entity, etag='W/"1"')

    def upsert_entity(self, entity):
        self.entities[(entity["PartitionKey"], entity["RowKey"])] = dict(
            entity, etag='W/"1"'
        )

    def get_entity(self, *, partition_key, row_key):
        try:
            return dict(self.entities[(partition_key, row_key)])
        except KeyError as exc:
            raise _SweepStorageError(404) from exc

    def delete_entity(self, *, partition_key, row_key):
        try:
            del self.entities[(partition_key, row_key)]
        except KeyError as exc:
            raise _SweepStorageError(404) from exc
        self.deleted.append(row_key)

    def query_entities(self, *, query_filter):
        # Only the shape this module emits is understood; anything else is a
        # test that has drifted from the query it means to exercise.
        parts = query_filter.split("'")
        partition, low, high = parts[1], parts[3], parts[5]
        return [
            dict(entity)
            for (entity_partition, row_key), entity in sorted(self.entities.items())
            if entity_partition == partition and low <= row_key < high
        ]


class _SweepStorageError(Exception):
    def __init__(self, status_code):
        super().__init__(str(status_code))
        self.status_code = status_code


class _ScopeGuardTable(_RangeTable):
    """Azure-style CAS rows, with no delete permission or cross-call lock."""

    def __init__(self):
        super().__init__()
        self.version = 0

    def upsert_entity(self, entity):
        self.version += 1
        self.entities[(entity["PartitionKey"], entity["RowKey"])] = dict(
            entity, etag=str(self.version)
        )

    def create_entity(self, entity):
        if (entity["PartitionKey"], entity["RowKey"]) in self.entities:
            raise _SweepStorageError(409)
        self.upsert_entity(entity)

    def update_entity(self, entity, *, mode, etag, match_condition):
        from azure.core import MatchConditions

        assert match_condition == MatchConditions.IfNotModified
        current = self.entities[(entity["PartitionKey"], entity["RowKey"])]
        if current["etag"] != etag:
            raise _SweepStorageError(412)
        self.upsert_entity(entity)

    def delete_entity(self, **kwargs):
        pytest.fail("runtime scope guards must not require delete permission")


@pytest.fixture
def pairing_replicas(monkeypatch):
    # These tests exercise the real Azure backend even without optional SDK
    # packages; only the enum imports are substituted, never its CAS logic.
    try:
        import azure.core
        import azure.data.tables
    except ImportError:
        for name in ("azure", "azure.core", "azure.data", "azure.data.tables"):
            module = types.ModuleType(name)
            module.__path__ = []
            monkeypatch.setitem(sys.modules, name, module)
        sys.modules["azure.core"].MatchConditions = types.SimpleNamespace(
            IfNotModified="IfNotModified"
        )
        sys.modules["azure.data.tables"].UpdateMode = types.SimpleNamespace(MERGE="merge")

    table = _ScopeGuardTable()
    backend_a = AzureTableSecurityStateBackend(table)
    backend_b = AzureTableSecurityStateBackend(table)
    pairings = DevicePairingRegistry(
        b"server secret", backend=backend_a, clock=lambda: 100
    )
    first = CredentialRegistry(
        b"server secret", backend=backend_a, pairing_registry=pairings
    )
    second = CredentialRegistry(
        b"server secret", backend=backend_b,
        pairing_registry=DevicePairingRegistry(
            b"server secret", backend=backend_b, clock=lambda: 100
        ),
    )
    writer = first.register_writer(
        _installation(b"owner"), "scope", b"w" * 32, b"s" * 32
    )
    code = pairings.create(writer.namespace, writer.local_user_scope).code
    binding = _consume_pairing(pairings, code)
    assert binding is not None
    return first, second, writer, binding, table


def test_distributed_revoke_contends_with_pair_after_owner_check(
    pairing_replicas, monkeypatch
):
    first, second, writer, binding, _table = pairing_replicas
    store_device = first._store_device_locked
    contended = []

    def pause_before_device_write(device):
        # A has already consumed the code and checked the active writer.
        # B must not report a successful cascade while A can still write.
        with pytest.raises(SecurityStateUnavailable):
            second.revoke_writer_and_devices(writer.credential_id)
        contended.append(True)
        assert second.resolve_writer(writer.credential_id) is not None
        assert second.list_devices_for_scope(writer.namespace, "scope") == ()
        store_device(device)

    monkeypatch.setattr(first, "_store_device_locked", pause_before_device_write)
    device = first._pair_device_binding(binding, b"k" * 32)
    assert contended == [True]
    assert second.resolve_device(device.credential_id) is not None
    assert second.revoke_writer_and_devices(writer.credential_id)
    assert first.resolve_writer(writer.credential_id) is None
    assert first.resolve_device(device.credential_id) is None
    with pytest.raises(ValueError, match="pairing owner is revoked"):
        first._pair_device_binding(binding, b"k" * 32)
    assert second.revoke_writer_and_devices(writer.credential_id)


def test_distributed_pair_contends_with_revoke_then_refuses_revoked_owner(
    pairing_replicas, monkeypatch
):
    first, second, writer, binding, _table = pairing_replicas
    scan_devices = second._all_devices_for_scope_locked
    contended = []

    def pause_before_cascade(namespace, scope):
        with pytest.raises(SecurityStateUnavailable):
            first._pair_device_binding(binding, b"k" * 32)
        contended.append(True)
        return scan_devices(namespace, scope)

    monkeypatch.setattr(second, "_all_devices_for_scope_locked", pause_before_cascade)
    assert second.revoke_writer_and_devices(writer.credential_id)
    assert contended == [True]
    with pytest.raises(ValueError, match="pairing owner is revoked"):
        first._pair_device_binding(binding, b"k" * 32)
    assert first.list_devices_for_scope(writer.namespace, "scope") == ()


def test_pair_write_after_lease_loss_is_not_returned(pairing_replicas, monkeypatch):
    first, second, writer, binding, _table = pairing_replicas
    now = [100.0]
    first._clock = lambda: now[0]
    second._clock = lambda: now[0]
    create = first._backend.create
    raced = False

    def revoke_before_device_create(kind, key, value):
        nonlocal raced
        if kind == "device" and not raced:
            raced = True
            now[0] = 200.0
            assert second.revoke_writer_and_devices(writer.credential_id)
        return create(kind, key, value)

    monkeypatch.setattr(first._backend, "create", revoke_before_device_create)
    with pytest.raises(SecurityStateUnavailable):
        first._pair_device_binding(binding, b"k" * 32)

    assert raced
    assert second.resolve_writer(writer.credential_id) is None
    listed = second.list_devices_for_scope(writer.namespace, "scope")
    assert all(device.revoked and not device.active for device in listed)
    assert second.revoke_writer_and_devices(writer.credential_id)
    assert all(
        device.revoked and not device.active
        for device in second.list_devices_for_scope(writer.namespace, "scope")
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_revoke_rereads_writer_after_shared_guard(pairing_replicas, monkeypatch, legacy):
    first, second, writer, _binding, _table = pairing_replicas
    row_key = first._credential_digest(writer.credential_id).hex()
    handle = writer.credential_id
    if legacy:
        value = first._backend.read("writer", row_key)
        value["credential_id"] = writer.credential_id
        first._backend.write("writer", row_key, value)
        handle = row_key
    assert second.lookup_writer(handle).subject is None
    update = second._backend.update
    changed = False

    def change_writer_before_acquisition(kind, key, transform):
        nonlocal changed
        if kind == _PAIRING_SCOPE_GUARD_KIND and not changed:
            changed = True
            value = first._backend.read("writer", row_key)
            value["subject"] = "newer-subject"
            first._backend.write("writer", row_key, value)
        return update(kind, key, transform)

    monkeypatch.setattr(second._backend, "update", change_writer_before_acquisition)
    assert second.revoke_writer_and_devices(handle)
    stored = first._backend.read("writer", row_key)
    assert stored["subject"] == "newer-subject"
    assert stored["revoked"] is True
    assert stored["active"] is False
    assert "credential_id" not in stored


@pytest.mark.parametrize("existing_guard", [False, True])
def test_scope_guard_cas_conflict_cannot_admit_two_holders(
    pairing_replicas, monkeypatch, existing_guard
):
    first, second, writer, binding, table = pairing_replicas
    if existing_guard:
        with first._lock, first._pairing_scope_guard_locked(writer.namespace, "scope"):
            pass
    method = "update_entity" if existing_guard else "create_entity"
    write_entity = getattr(table, method)
    competing_guard = second._pairing_scope_guard_locked(writer.namespace, "scope")
    entered = False

    def compete_between_read_and_cas(entity, **kwargs):
        nonlocal entered
        if entity["RowKey"].startswith(_PAIRING_SCOPE_GUARD_KIND + ":") and not entered:
            entered = True
            competing_guard.__enter__()
        return write_entity(entity, **kwargs)

    monkeypatch.setattr(table, method, compete_between_read_and_cas)
    try:
        with second._lock, pytest.raises(SecurityStateUnavailable):
            first._pair_device_binding(binding, b"k" * 32)
        assert entered
        assert second.list_devices_for_scope(writer.namespace, "scope") == ()
    finally:
        if entered:
            competing_guard.__exit__(None, None, None)
    assert second.revoke_writer_and_devices(writer.credential_id)


def test_pairing_code_survives_guard_contention_but_not_owner_revocation(
    pairing_replicas, monkeypatch
):
    first, second, writer, _binding, table = pairing_replicas
    retry_code = first._pairing_registry.create(
        writer.namespace, writer.local_user_scope
    ).code
    revoked_code = first._pairing_registry.create(
        writer.namespace, writer.local_user_scope
    ).code
    competing_guard = second._pairing_scope_guard_locked(
        writer.namespace, writer.local_user_scope
    )
    entered = False
    create_entity = table.create_entity

    # This uses the Azure-style CAS backend and an in-memory table stand-in;
    # it exercises the real compare-and-swap path but is not a live Azure test.
    def contend(entity, **kwargs):
        nonlocal entered
        if entity["RowKey"].startswith(_PAIRING_SCOPE_GUARD_KIND + ":") and not entered:
            entered = True
            competing_guard.__enter__()
        return create_entity(entity, **kwargs)

    monkeypatch.setattr(table, "create_entity", contend)
    try:
        with second._lock, pytest.raises(SecurityStateUnavailable):
            first.pair_device_code(
                retry_code,
                b"k" * 32,
                pairing_registry=first._pairing_registry,
            )
        assert entered
        assert first._pairing_registry.peek(retry_code) is not None
    finally:
        if entered:
            competing_guard.__exit__(None, None, None)

    device = first.pair_device_code(
        retry_code,
        b"k" * 32,
        pairing_registry=first._pairing_registry,
    )
    assert second.resolve_device(device.credential_id) is not None

    assert second.revoke_writer_and_devices(writer.credential_id)
    assert first._pairing_registry.peek(revoked_code) is None
    with pytest.raises(ValueError):
        first.pair_device_code(
            revoked_code,
            b"z" * 32,
            pairing_registry=first._pairing_registry,
        )


def test_pairing_guard_is_exact_scope(pairing_replicas):
    first, second, writer, _binding, _table = pairing_replicas
    same_namespace = first.register_writer(
        _installation(b"owner"), "other-scope", b"w" * 32, b"s" * 32
    )
    other_namespace = first.register_writer(
        _installation(b"other"), "scope", b"w" * 32, b"s" * 32
    )
    with first._lock, first._pairing_scope_guard_locked(writer.namespace, "scope"):
        assert second.revoke_writer_and_devices(same_namespace.credential_id)
        assert second.revoke_writer_and_devices(other_namespace.credential_id)
        with pytest.raises(SecurityStateUnavailable):
            second.revoke_writer_and_devices(writer.credential_id)
    assert second.revoke_writer_and_devices(writer.credential_id)


def test_expired_pairing_guard_is_reclaimable(pairing_replicas):
    first, second, writer, _binding, _table = pairing_replicas
    key = first._pairing_scope_guard_key(writer.namespace, "scope")
    first._backend.write(
        _PAIRING_SCOPE_GUARD_KIND,
        key,
        {"owner": "stale-holder", "expires_at": 0.0},
    )

    assert second.revoke_writer_and_devices(writer.credential_id)
    assert second.resolve_writer(writer.credential_id) is None


def test_scope_guard_cas_exhaustion_is_bounded_and_retryable(pairing_replicas, monkeypatch):
    first, second, writer, _binding, table = pairing_replicas
    with first._lock, first._pairing_scope_guard_locked(writer.namespace, "scope"):
        pass
    attempts = []

    def conflict(entity, **kwargs):
        assert entity["RowKey"].startswith(_PAIRING_SCOPE_GUARD_KIND + ":")
        attempts.append(True)
        raise _SweepStorageError(412)

    with monkeypatch.context() as patch:
        patch.setattr(table, "update_entity", conflict)
        with pytest.raises(SecurityStateUnavailable):
            second.revoke_writer_and_devices(writer.credential_id)
    assert len(attempts) == 5
    assert first.resolve_writer(writer.credential_id) is not None
    assert second.revoke_writer_and_devices(writer.credential_id)


@pytest.mark.parametrize("operation", ["pair", "revoke"])
@pytest.mark.parametrize("commit_before_error", [False, True])
def test_scope_guard_acquisition_failure_is_safe_and_bounded(
    pairing_replicas, monkeypatch, operation, commit_before_error
):
    first, second, writer, binding, _table = pairing_replicas
    update = first._backend.update

    def fail_update(kind, key, transform):
        if kind == _PAIRING_SCOPE_GUARD_KIND:
            if commit_before_error:
                update(kind, key, transform)
            raise OSError("lost guard update response")
        return update(kind, key, transform)

    monkeypatch.setattr(first._backend, "update", fail_update)
    if commit_before_error:
        # A lost response is recoverable because the unique owner is read back
        # before the guarded operation is admitted.
        if operation == "pair":
            device = first._pair_device_binding(binding, b"k" * 32)
            assert second.resolve_device(device.credential_id) is not None
        else:
            assert first.revoke_writer_and_devices(writer.credential_id)
    else:
        with pytest.raises(SecurityStateUnavailable):
            if operation == "pair":
                first._pair_device_binding(binding, b"k" * 32)
            else:
                first.revoke_writer_and_devices(writer.credential_id)
    if commit_before_error:
        if operation == "pair":
            assert second.resolve_writer(writer.credential_id) is not None
            assert len(second.list_devices_for_scope(writer.namespace, "scope")) == 1
        else:
            assert second.resolve_writer(writer.credential_id) is None
    else:
        assert second.resolve_writer(writer.credential_id) is not None
        assert second.list_devices_for_scope(writer.namespace, "scope") == ()
        assert second.revoke_writer_and_devices(writer.credential_id)


@pytest.mark.parametrize("operation", ["pair", "revoke"])
@pytest.mark.parametrize("commit_before_error", [False, True])
def test_scope_guard_release_failure_is_safe_and_bounded(
    pairing_replicas, monkeypatch, operation, commit_before_error
):
    first, second, writer, binding, _table = pairing_replicas
    update = first._backend.update
    acquired = False

    def fail_release(kind, key, transform):
        nonlocal acquired
        if kind == _PAIRING_SCOPE_GUARD_KIND:
            if acquired:
                if commit_before_error:
                    update(kind, key, transform)
                raise OSError("lost guard release response")
            acquired = True
        return update(kind, key, transform)

    monkeypatch.setattr(first._backend, "update", fail_release)
    if commit_before_error:
        # The release response may be lost after its CAS committed; a read of
        # owner=None proves that the scope is available for the next retry.
        if operation == "pair":
            device = first._pair_device_binding(binding, b"k" * 32)
            assert second.resolve_device(device.credential_id) is not None
            assert second.revoke_writer_and_devices(writer.credential_id)
        else:
            assert first.revoke_writer_and_devices(writer.credential_id)
        assert second.resolve_writer(writer.credential_id) is None
    else:
        with pytest.raises(SecurityStateUnavailable):
            if operation == "pair":
                first._pair_device_binding(binding, b"k" * 32)
            else:
                first.revoke_writer_and_devices(writer.credential_id)
        with pytest.raises(SecurityStateUnavailable):
            second.revoke_writer_and_devices(writer.credential_id)


@pytest.mark.parametrize("commit_before_error", [False, True])
def test_device_write_failure_releases_guard_for_revoke_retry(
    pairing_replicas, monkeypatch, commit_before_error
):
    first, second, writer, binding, _table = pairing_replicas
    create = first._backend.create

    def fail_device_write(kind, key, value):
        if kind == "device":
            if commit_before_error:
                create(kind, key, value)
            raise OSError("device write failed")
        return create(kind, key, value)

    monkeypatch.setattr(first._backend, "create", fail_device_write)
    with pytest.raises(OSError, match="device write failed"):
        first._pair_device_binding(binding, b"k" * 32)
    assert second.revoke_writer_and_devices(writer.credential_id)
    assert all(
        device.revoked and not device.active
        for device in second.list_devices_for_scope(writer.namespace, "scope")
    )


@pytest.mark.parametrize("failed_kind", ["device-pairing", "device", "writer"])
def test_partial_cascade_failure_releases_guard_for_retry(
    pairing_replicas, monkeypatch, failed_kind
):
    first, second, writer, binding, _table = pairing_replicas
    device = first._pair_device_binding(binding, b"k" * 32)
    code = first._pairing_registry.create(writer.namespace, "scope").code

    def failing(write):
        def call(kind, *args):
            if kind == failed_kind:
                raise OSError("cascade write failed")
            return write(kind, *args)
        return call

    with monkeypatch.context() as patch:
        for op in ("write", "update"):
            patch.setattr(second._backend, op, failing(getattr(second._backend, op)))
        with pytest.raises(OSError, match="cascade write failed"):
            second.revoke_writer_and_devices(writer.credential_id)
    # A different replica can finish the partial cascade after release.
    assert first.revoke_writer_and_devices(writer.credential_id)
    assert second.resolve_device(device.credential_id) is None
    assert second.resolve_writer(writer.credential_id) is None
    assert _consume_pairing(first._pairing_registry, code) is None


def test_azure_scan_separates_kinds_that_share_a_prefix():
    """``context`` and ``context-index`` are one range apart, not one prefix."""

    table = _RangeTable()
    backend = AzureTableSecurityStateBackend(table)
    context_key = hashlib.sha256(b"context").hexdigest()
    index_key = hashlib.sha256(b"index").hexdigest()
    device_key = hashlib.sha256(b"device").hexdigest()
    seen_key = hashlib.sha256(b"seen").hexdigest()
    backend.write("context", context_key, {"expires_at": 1.0})
    backend.write("context-index", index_key, {"expires_at": 1.0})
    backend.write("device", device_key, {"namespace": "n"})
    backend.write(DEVICE_SEEN_RECORD_KIND, seen_key, {"last_seen_at": 1.0})

    assert backend.iter_records("context", limit=10) == [
        (context_key, {"expires_at": 1.0})
    ]
    assert backend.iter_records("context-index", limit=10) == [
        (index_key, {"expires_at": 1.0})
    ]
    assert backend.iter_records("device", limit=10) == [
        (device_key, {"namespace": "n"})
    ]
    assert backend.iter_records(DEVICE_SEEN_RECORD_KIND, limit=10) == [
        (seen_key, {"last_seen_at": 1.0})
    ]


def test_azure_sweep_deletes_only_expired_rows_of_swept_kinds():
    clock = _SweepClock(100_000.0)
    table = _RangeTable()
    backend = AzureTableSecurityStateBackend(table)
    disable_public_api(backend, reason="budget-100")
    stale = hashlib.sha256(b"stale").hexdigest()
    live = hashlib.sha256(b"live").hexdigest()
    backend.write("nonce", stale, {"expires_at": clock.value - 10_000})
    backend.write("nonce", live, {"expires_at": clock.value + 10_000})

    assert ExpiredRecordSweeper(backend, clock=clock).sweep() == 1
    assert table.deleted == [f"nonce:{stale}"]
    assert read_kill_switch(backend).public_enabled is False
    assert backend.read("nonce", live) is not None


def test_azure_backend_refuses_to_delete_an_unaddressable_row():
    table = _RangeTable()
    backend = AzureTableSecurityStateBackend(table)
    with pytest.raises(ValueError):
        backend.delete("Kill-Switch", KILL_SWITCH_KEY)
    with pytest.raises(ValueError):
        backend.delete("nonce", "not-a-digest")
    with pytest.raises(ValueError):
        backend.iter_records("NONCE", limit=10)
    assert backend.delete("nonce", hashlib.sha256(b"absent").hexdigest()) is False
    assert table.deleted == []
    assert _json is not None


def test_a_pass_stops_at_its_deletion_budget_and_resumes_next_time():
    """A pass is latency on somebody's refresh, so it is bounded in rows too.

    A backlog therefore drains across several passes rather than in one long
    request, and the budget is what stops the first pass after a deploy from
    trying to delete a year of accumulated rows inline.
    """

    clock = _SweepClock(100_000.0)
    backend = MemorySecurityStateBackend()
    for index in range(25):
        _expiring(backend, "nonce", b"old-%d" % index, clock.value - 10_000)

    sweeper = ExpiredRecordSweeper(backend, clock=clock, delete_limit=10)
    assert sweeper.sweep() == 10
    assert len(backend.iter_records("nonce", limit=100)) == 15
    assert sweeper.sweep() == 10
    assert sweeper.sweep() == 5
    assert sweeper.sweep() == 0
    assert backend.iter_records("nonce", limit=100) == []
