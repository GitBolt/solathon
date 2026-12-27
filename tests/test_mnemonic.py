"""BIP-39 and SLIP-0010 vectors, cross-checked against the Solana CLI."""

import pytest

from solathon.mnemonic import (
    DEFAULT_DERIVATION_PATH,
    derivation_path,
    derive_ed25519_seed,
    entropy_to_mnemonic,
    generate_mnemonic,
    is_valid_mnemonic,
    keypair_from_mnemonic,
    keypair_from_seed_phrase,
    mnemonic_to_entropy,
    mnemonic_to_seed,
)

ABANDON = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)
ZOO_24 = "zoo " * 23 + "vote"


def test_wordlist_is_the_canonical_bip39_english_list() -> None:
    import hashlib

    from solathon._bip39_english import WORDS

    assert len(WORDS) == 2048
    assert list(WORDS) == sorted(WORDS)
    digest = hashlib.sha256(("\n".join(WORDS) + "\n").encode()).hexdigest()
    assert digest == "2f5eed53a4727b4bf8880d8f3f199efc90e58503646d9ff8eff3a2ed3b24dbda"


@pytest.mark.parametrize(
    ("entropy_hex", "phrase", "seed_hex"),
    [
        (
            "00" * 16,
            ABANDON,
            "c55257c360c07c72029aebc1b53c05ed0362ada38ead3e3e9efa3708e5349553"
            "1f09a6987599d18264c1e1c92f2cf141630c7a3c4ab7c81b2f001698e7463b04",
        ),
        (
            "ff" * 32,
            ZOO_24,
            "dd48c104698c30cfe2b6142103248622fb7bb0ff692eebb00089b32d22484e16"
            "13912f0a5b694407be899ffd31ed3992c456cdf60f5d4564b8ba3f05a69890ad",
        ),
    ],
)
def test_bip39_reference_vectors(entropy_hex: str, phrase: str, seed_hex: str) -> None:
    entropy = bytes.fromhex(entropy_hex)
    assert entropy_to_mnemonic(entropy) == phrase
    assert mnemonic_to_entropy(phrase) == entropy
    assert mnemonic_to_seed(phrase, "TREZOR").hex() == seed_hex


@pytest.mark.parametrize(
    ("seed_hex", "path", "key_hex"),
    [
        (
            "000102030405060708090a0b0c0d0e0f",
            "m",
            "2b4be7f19ee27bbf30c667b642d5f4aa69fd169872f8fc3059c08ebae2eb19e7",
        ),
        (
            "000102030405060708090a0b0c0d0e0f",
            "m/0'",
            "68e0fe46dfb67e368c75379acec591dad19df3cde26e63b93a8e704f1dade7a3",
        ),
        (
            "000102030405060708090a0b0c0d0e0f",
            "m/0'/1'/2'/2'/1000000000'",
            "8f94d394a8e8fd6b1bc2f3f49f5c47e385281d5c17e65324b0f62483e37e8793",
        ),
        (
            "fffcf9f6f3f0edeae7e4e1dedbd8d5d2cfccc9c6c3c0bdbab7b4b1aeaba8a5a2"
            "9f9c999693908d8a8784817e7b7875726f6c696663605d5a5754514e4b484542",
            "m/0'/2147483647'/1'/2147483646'/2'",
            "551d333177df541ad876a60ea71f00447931c0a9da16f227c11ea080d7391b8d",
        ),
    ],
)
def test_slip10_ed25519_reference_vectors(
    seed_hex: str, path: str, key_hex: str
) -> None:
    assert derive_ed25519_seed(bytes.fromhex(seed_hex), path).hex() == key_hex


@pytest.mark.parametrize(
    ("kwargs", "address"),
    [
        # `solana-keygen pubkey prompt://?key=0/0`, Phantom account 1
        ({}, "HAgk14JpMQLgt6rVgv7cBQFJWFto5Dqxi472uT3DKpqk"),
        # `solana-keygen pubkey prompt://?key=1/0`, Phantom account 2
        ({"account": 1}, "Hh8QwFUA6MtVu1qAoq12ucvFHNwCcVTV7hpWjeY1Hztb"),
        # `solana-keygen pubkey prompt://?key=0`
        ({"path": "m/44'/501'/0'"}, "GjJyeC1r2RgkuoCWMyPYkCWSGSGLcz266EaAkLA27AhL"),
        # `solana-keygen pubkey prompt://`
        ({"path": "m/44'/501'"}, "D2PPQSYFe83nDzk96FqGumVU8JA7J8vj2Rhjc2oXzEi5"),
    ],
)
def test_keypairs_match_the_solana_cli(kwargs: dict, address: str) -> None:
    assert str(keypair_from_mnemonic(ABANDON, **kwargs).public_key) == address


def test_cli_style_seed_phrase_keypair() -> None:
    # `solana-keygen recover` with no derivation path, and
    # solders `Keypair.from_seed_phrase_and_passphrase`.
    keypair = keypair_from_seed_phrase(ABANDON)
    assert str(keypair.public_key) == "EHqmfkN89RJ7Y33CXM6uCzhVeuywHoJXZZLszBHHZy7o"
    assert keypair_from_seed_phrase("not a bip39 phrase", "x").public_key is not None
    with pytest.raises(ValueError):
        keypair_from_seed_phrase("not a bip39 phrase", validate=True)


def test_keypair_classmethods_match_module_functions() -> None:
    from solathon import Keypair

    assert Keypair.from_mnemonic(ABANDON) == keypair_from_mnemonic(ABANDON)
    assert Keypair.from_mnemonic(ABANDON, account=3) == keypair_from_mnemonic(
        ABANDON, path="m/44'/501'/3'/0'"
    )
    assert Keypair.from_seed_phrase_and_passphrase(
        ABANDON, "pw"
    ) == keypair_from_seed_phrase(ABANDON, "pw")


def test_unmarked_path_segments_are_hardened() -> None:
    seed = mnemonic_to_seed(ABANDON)
    assert derive_ed25519_seed(seed, "m/44/501/0/0") == derive_ed25519_seed(
        seed, DEFAULT_DERIVATION_PATH
    )
    assert derive_ed25519_seed(seed, "m/44h/501h/0h/0h") == derive_ed25519_seed(
        seed, DEFAULT_DERIVATION_PATH
    )


@pytest.mark.parametrize("word_count", [12, 15, 18, 21, 24])
def test_generated_phrases_round_trip(word_count: int) -> None:
    phrase = generate_mnemonic(word_count)
    assert len(phrase.split()) == word_count
    assert is_valid_mnemonic(phrase)
    assert entropy_to_mnemonic(mnemonic_to_entropy(phrase)) == phrase
    assert generate_mnemonic(word_count) != phrase


def test_phrase_whitespace_and_case_are_normalized() -> None:
    messy = "  " + ABANDON.upper().replace(" ", "\n  ") + "\t"
    assert mnemonic_to_seed(messy) == mnemonic_to_seed(ABANDON)


def test_passphrase_changes_the_wallet() -> None:
    assert keypair_from_mnemonic(ABANDON, "hunter2") != keypair_from_mnemonic(ABANDON)


@pytest.mark.parametrize(
    ("phrase", "message"),
    [
        ("abandon " * 12, "checksum"),
        ("abandon " * 11, "12, 15, 18, 21 or 24 words"),
        (ABANDON.replace("about", "solathon"), "word 12 is not in"),
    ],
)
def test_invalid_phrases_are_rejected(phrase: str, message: str) -> None:
    assert not is_valid_mnemonic(phrase)
    with pytest.raises(ValueError, match=message):
        mnemonic_to_seed(phrase)


def test_errors_never_echo_secret_words() -> None:
    with pytest.raises(ValueError) as error:
        mnemonic_to_entropy(ABANDON.replace("about", "hunter2secret"))
    assert "hunter2secret" not in str(error.value)


def test_validation_can_be_skipped_for_foreign_wordlists() -> None:
    phrase = "abandon " * 12
    assert len(mnemonic_to_seed(phrase, validate=False)) == 64
    assert keypair_from_mnemonic(phrase, validate=False).public_key is not None


@pytest.mark.parametrize(
    "path", ["44'/501'/0'/0'", "m/44'/x'", "m//0'", "m/2147483648'", "m/-1'", ""]
)
def test_malformed_paths_are_rejected(path: str) -> None:
    with pytest.raises(ValueError):
        derive_ed25519_seed(mnemonic_to_seed(ABANDON), path)


def test_argument_validation() -> None:
    with pytest.raises(ValueError):
        generate_mnemonic(13)
    with pytest.raises(ValueError):
        entropy_to_mnemonic(bytes(17))
    with pytest.raises(ValueError):
        derive_ed25519_seed(bytes(8))
    with pytest.raises(ValueError):
        derivation_path(-1)
    with pytest.raises(TypeError):
        derivation_path("0")  # type: ignore[arg-type]
    assert derivation_path(2) == "m/44'/501'/2'/0'"
    assert derivation_path(2, None) == "m/44'/501'/2'"
    assert derivation_path(2, 1) == "m/44'/501'/2'/1'"


# Addresses generated with solders 0.26 Keypair.from_seed_phrase_and_passphrase.
@pytest.mark.parametrize(
    ("phrase", "passphrase", "address"),
    [
        (ABANDON, "\u00e9", "DYQypoJRLUHgQzgaMivqxjvCkvhgN6En1VsnYLkvCq29"),
        (ABANDON, "e\u0301", "CVMr8TBVTxM3qVY8uydS3ZKx7sGxYUM4ZGASGDKctbxM"),
        (ABANDON + " ", "", "FDUgdDPfebPMsZQm11x7st5ZkePoe1nbah1LynpzWe1p"),
        (" " + ABANDON, "", "33QVKBnLiUxwrY3KeZ3Do3RmKBYroKhFP7QCGiwHZZhV"),
        (
            ABANDON.replace(" ", "  ", 1),
            "",
            "BohjPfcoWnZgV3Y38x88CP37gcQk8ETJDdv4WtXL7nDJ",
        ),
        (ABANDON.upper(), "", "GDMrCCvyXSv8rVHXbtL82MsB5XYaq1F44ak8tLwGVB6B"),
        (
            "caf\u00e9 not bip39",
            "\ufb01",
            "qUkkCqbYAGjNkzxdsX2wnJ7zgirBBQaqByfGtE67KPp",
        ),
    ],
)
def test_cli_style_derivation_uses_the_raw_phrase_bytes(
    phrase: str, passphrase: str, address: str
) -> None:
    assert str(keypair_from_seed_phrase(phrase, passphrase).public_key) == address


def test_bip39_seed_still_normalizes_unicode() -> None:
    assert mnemonic_to_seed(ABANDON, "\u00e9") == mnemonic_to_seed(ABANDON, "e\u0301")


@pytest.mark.parametrize("value", [16, 32, True, "x" * 32, [0] * 32])
def test_secret_inputs_must_be_bytes_like(value: object) -> None:
    with pytest.raises(TypeError, match="bytes-like"):
        entropy_to_mnemonic(value)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bytes-like"):
        derive_ed25519_seed(value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("path", "position"),
    [
        ("hiddenword", None),
        ("m/44'/hiddenword/0'", 2),
        ("m/44'/501'/98765432109876", 3),
    ],
)
def test_path_errors_never_echo_the_path(path: str, position: int | None) -> None:
    with pytest.raises(ValueError) as error:
        derive_ed25519_seed(bytes(64), path)
    message = str(error.value)
    assert "hiddenword" not in message and "98765432109876" not in message
    assert DEFAULT_DERIVATION_PATH in message
    if position is not None:
        assert f"segment {position} " in message
