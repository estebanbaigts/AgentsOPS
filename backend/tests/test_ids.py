from agentops_server.core.ids import uuid7


def test_uuid7_version_variant_and_timestamp() -> None:
    value = uuid7(now_ms=1_700_000_000_123)
    assert value.version == 7
    assert value.variant == "specified in RFC 4122"
    assert value.int >> 80 == 1_700_000_000_123


def test_uuid7_sorts_by_time_and_is_unique() -> None:
    earlier, later = uuid7(now_ms=1000), uuid7(now_ms=1001)
    assert earlier < later
    assert len({uuid7(now_ms=5) for _ in range(1000)}) == 1000
