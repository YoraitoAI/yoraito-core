import keyring.errors

from yoraito_core.secretstore import CHUNK_CHARS, KeyringSecretStore, MemorySecretStore


class FakeKeyring:
    """Mimics Windows Credential Manager's per-entry size cap."""

    def __init__(self, max_chars: int = 1280) -> None:
        self.max_chars = max_chars
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service, name):
        return self.entries.get((service, name))

    def set_password(self, service, name, value):
        if len(value) > self.max_chars:
            raise ValueError("entry too large")
        self.entries[(service, name)] = value

    def delete_password(self, service, name):
        if (service, name) not in self.entries:
            raise keyring.errors.PasswordDeleteError(name)
        del self.entries[(service, name)]


def test_short_value_is_one_entry():
    kr = FakeKeyring()
    store = KeyringSecretStore("t", backend=kr)
    store.set("a", "short")
    assert store.get("a") == "short"
    assert len(kr.entries) == 1


def test_long_value_is_chunked_and_round_trips():
    kr = FakeKeyring()
    store = KeyringSecretStore("t", backend=kr)
    value = "x" * 4096  # an Intuit access token can be this long
    store.set("tok", value)
    assert store.get("tok") == value
    assert len(kr.entries) == 1 + -(-4096 // CHUNK_CHARS)


def test_overwrite_long_with_short_removes_chunks():
    kr = FakeKeyring()
    store = KeyringSecretStore("t", backend=kr)
    store.set("tok", "y" * 3000)
    store.set("tok", "z")
    assert store.get("tok") == "z"
    assert list(kr.entries) == [("t", "tok")]


def test_missing_chunk_reads_as_missing():
    kr = FakeKeyring()
    store = KeyringSecretStore("t", backend=kr)
    store.set("tok", "y" * 3000)
    del kr.entries[("t", "tok#1")]
    assert store.get("tok") is None


def test_delete_and_memory_store():
    kr = FakeKeyring()
    store = KeyringSecretStore("t", backend=kr)
    store.set("tok", "y" * 3000)
    store.delete("tok")
    store.delete("tok")
    assert kr.entries == {}
    mem = MemorySecretStore()
    mem.set("k", "v")
    assert mem.get("k") == "v"
    mem.delete("k")
    assert mem.get("k") is None
