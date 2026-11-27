"""Tests for secret and PII redaction during ingestion."""

from forge.security.redactor import SecretRedactor


def test_redactor_masks_tokens_credentials_and_pii() -> None:
    redactor = SecretRedactor(enabled=True)
    jwt_sample = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    raw = (
        "Failed calling API with sk-proj-abcdefghijklmnopqrstuvwxyz123456 "
        "and GitHub token ghp_1234567890abcdefghijklmnopqrstuv "
        "and AWS AKIAIOSFODNN7EXAMPLE and Google AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namwQ1234. "
        "DB: postgresql://admin:supersecretpass@prod-db.internal:5432/app "
        "Header Authorization: Bearer mySecretBearerTokenValue99 "
        f"JWT {jwt_sample} "
        "Internal URL http://192.168.10.25:8080/metrics "
        "Contact alice.dev@example.com or 415-555-0199 "
        "password=myTopSecretValue123"
    )
    res = redactor.redact(raw)

    assert "sk-proj-" not in res.text
    assert "ghp_1234" not in res.text
    assert "AKIAIOSFODNN7EXAMPLE" not in res.text
    assert "AIzaSyDa" not in res.text
    assert "supersecretpass" not in res.text
    assert "mySecretBearerTokenValue99" not in res.text
    assert "eyJhbGciOiJIUzI1NiIs" not in res.text
    assert "192.168.10.25" not in res.text
    assert "alice.dev@example.com" not in res.text
    assert "415-555-0199" not in res.text
    assert "myTopSecretValue123" not in res.text
    assert "[REDACTED:API_KEY]" in res.text
    assert "[REDACTED:GITHUB_TOKEN]" in res.text
    assert "[REDACTED:DB_URI]" not in res.text  # Preserves scheme + host
    assert "postgresql://[REDACTED:CREDENTIALS]@prod-db.internal:5432/app" in res.text
    assert res.total_redactions >= 10


def test_redactor_preserves_commit_shas_public_urls_and_localhost() -> None:
    redactor = SecretRedactor(enabled=True, allowlist=["safe-allowlisted-token"])
    raw = (
        "Commit 3f8a2c1d9e0b7a6c5d4e3f2a1b0c9d8e7f6a5b4c fixed CORS on "
        "http://localhost:8000/api/auth and follows https://modelcontextprotocol.io/docs "
        "using safe-allowlisted-token."
    )
    res = redactor.redact(raw)
    assert "3f8a2c1d9e0b7a6c5d4e3f2a1b0c9d8e7f6a5b4c" in res.text
    assert "http://localhost:8000/api/auth" in res.text
    assert "https://modelcontextprotocol.io/docs" in res.text
    assert "safe-allowlisted-token" in res.text
    assert res.total_redactions == 0
