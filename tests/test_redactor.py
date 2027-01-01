"""Tests for secret and PII redaction during ingestion."""

import pytest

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


@pytest.mark.parametrize(
    "header,footer",
    [
        ("-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----", "-----END OPENSSH PRIVATE KEY-----"),
    ],
)
def test_redactor_masks_multiline_pem_blocks(header: str, footer: str) -> None:
    redactor = SecretRedactor(enabled=True)
    pem = f"{header}\nMIIEpAIBAAKCAQEAfakekeybodyline1\nfakekeybodyline2==\n{footer}"
    res = redactor.redact(f"key:\n{pem}\nend")
    assert "fakekeybodyline1" not in res.text
    assert "[REDACTED:PRIVATE_KEY]" in res.text
    assert res.redacted_counts.get("PRIVATE_KEY") == 1


@pytest.mark.parametrize(
    "uri,expected",
    [
        (
            "postgres://appuser:s3cr3tpass@db.example.internal:5432/mydb?sslmode=require",
            "postgres://[REDACTED:CREDENTIALS]@db.example.internal:5432/mydb?sslmode=require",
        ),
        (
            "redis://default:redispass99@cache.example.internal:6379/0",
            "redis://[REDACTED:CREDENTIALS]@cache.example.internal:6379/0",
        ),
        (
            "mongodb+srv://svc:mongopass99@cluster0.example.net/app?retryWrites=true",
            "mongodb+srv://[REDACTED:CREDENTIALS]@cluster0.example.net/app?retryWrites=true",
        ),
    ],
)
def test_redactor_masks_db_uri_credentials_preserving_host(uri: str, expected: str) -> None:
    res = SecretRedactor(enabled=True).redact(f"DATABASE_URL={uri}")
    assert expected in res.text
    assert res.redacted_counts.get("DB_URI") == 1


@pytest.mark.parametrize(
    "category,sample",
    [
        ("SLACK_TOKEN", "xox" + "b-" + "1234567890-abcdef123456"),
        ("PYPI_TOKEN", "py" + "pi-" + "AgEIcHlwaS5vcmcCfakeTokenValue123456"),
        ("API_KEY", "sk-" + "ant-" + "api03-fakeAnthropicKeyValue12345"),
        (
            "JWT",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiJ0ZXN0LXVzZXIifQ."
            "syntheticSignaturePart12345678",
        ),
        ("AUTH_HEADER", "x-api-key: syntheticHeaderToken9876"),
        ("AUTH_HEADER", "Authorization: Bearer syntheticBearerToken9876"),
    ],
)
def test_redactor_masks_provider_tokens_and_headers(category: str, sample: str) -> None:
    res = SecretRedactor(enabled=True).redact(f"seen {sample} in log")
    assert res.redacted_counts.get(category) == 1
    assert "REDACTED" in res.text


def test_redactor_false_positive_guardrails() -> None:
    redactor = SecretRedactor(enabled=True, allowlist=["ALLOWLISTED_DUMMY_TOKEN_12345"])
    raw = (
        "short sha 3f8a2c1 and full sha 3f8a2c1d9e0b7a6c5d4e3f2a1b0c9d8e7f6a5b4c "
        "author 97215372+dev@users.noreply.github.com "
        "token ALLOWLISTED_DUMMY_TOKEN_12345 "
        "api_key=<YOUR_API_KEY> password=changeme "
        "VeryLongCamelCaseServiceIdentifierName "
        "very_long_snake_case_module_identifier_name "
        "http://localhost:3000/health http://127.0.0.1:8080/ping"
    )
    res = redactor.redact(raw)
    assert res.text == raw
    assert res.total_redactions == 0


def test_redactor_disabled_leaves_text_unchanged() -> None:
    raw = "password=myTopSecretValue123 alice@example.com"
    res = SecretRedactor(enabled=False).redact(raw)
    assert res.text == raw
    assert res.total_redactions == 0
