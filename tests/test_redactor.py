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
