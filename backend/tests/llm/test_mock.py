import pytest

from agentops_server.modules.llm.errors import LLMError
from agentops_server.modules.llm.mock import MARKERS, MockProvider
from agentops_server.modules.llm.types import LLMProvider, Message
from tests.llm.conftest import make_request


async def test_mock_is_deterministic() -> None:
    provider: LLMProvider = MockProvider(42)
    request = make_request(system="be brief")
    first, second = await provider.complete(request), await MockProvider(42).complete(request)
    assert first == second
    assert first.provider == "mock"
    assert first.model == "mock-small"
    assert first.text.endswith(".")
    assert 20 <= first.latency_ms < 500


async def test_seed_model_and_content_change_the_answer() -> None:
    request = make_request()
    texts = {(await MockProvider(seed).complete(request)).text for seed in range(8)}
    assert len(texts) > 1
    large = await MockProvider(42).complete(make_request(model="mock-large"))
    small = await MockProvider(42).complete(request)
    assert large.text != small.text


async def test_mock_token_counts() -> None:
    request = make_request(
        system="one two",
        messages=(
            Message(role="user", content="three four  five"),
            Message(role="assistant", content="six"),
        ),
    )
    response = await MockProvider(1).complete(request)
    assert response.input_tokens == 6
    assert response.output_tokens == len(response.text.split())
    assert response.finish_reason == "stop"


async def test_mock_respects_max_tokens() -> None:
    response = await MockProvider(1).complete(make_request(max_tokens=1))
    assert response.output_tokens == 1
    assert response.finish_reason == "length"


async def test_unknown_mock_model_is_invalid() -> None:
    with pytest.raises(LLMError) as caught:
        await MockProvider(1).complete(make_request(model="gpt-5.5"))
    assert caught.value.kind == "invalid_request"


@pytest.mark.parametrize(("marker", "error"), list(MARKERS.items()))
async def test_markers_raise_their_error(marker: str, error: type[LLMError]) -> None:
    content = f"please {marker} now"
    with pytest.raises(error) as caught:
        await MockProvider(1).complete(
            make_request(messages=(Message(role="user", content=content),))
        )
    assert caught.value.kind == marker.removeprefix("[mock:").removesuffix("]")
    with pytest.raises(error):
        await MockProvider(1).complete(make_request(system=marker))
