"""log_event pairing rules."""

from agentops import AgentOps
from tests.conftest import drain, spans


def _shape(items: list[dict[str, object]]) -> list[tuple[object, ...]]:
    return [(i["name"], i["kind"], i["phase"], i.get("status")) for i in spans(items)]


def test_call_and_result_pair_into_one_span(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.log_event("tool_call", "web_search", input={"q": "x"}, attributes={"a": 1})
        trace.log_event("tool_result", "web_search", output={"r": []}, attributes={"b": 2})
    start, end = spans(drain(client))
    assert start["span_id"] == end["span_id"]
    assert (start["phase"], start["kind"], start["input"]) == ("start", "tool_call", {"q": "x"})
    assert (end["phase"], end["status"], end["output"]) == ("end", "ok", {"r": []})
    assert end["attributes"] == {"a": 1, "b": 2}
    assert "input" not in end


def test_result_closes_the_most_recent_open_call_with_that_name(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.log_event("llm_call", "chat")
        trace.log_event("llm_call", "chat")
        trace.log_event("llm_call", "other")
        trace.log_event("llm_response", "chat", output="second")
        trace.log_event("llm_response", "chat", output="first")
    items = spans(drain(client))
    first, second, other = (i["span_id"] for i in items[:3])
    ends = {i["span_id"]: i for i in items[3:]}
    assert ends[second]["output"] == "second"
    assert ends[first]["output"] == "first"
    assert ends[other]["status"] == "unset"
    assert [i["span_id"] for i in items[3:]] == [second, first, other]


def test_result_without_matching_call_is_a_point_of_the_matching_kind(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.log_event("tool_call", "search")
        trace.log_event("llm_response", "search", output="x")
        trace.log_event("tool_result", "fetch", output="y")
    items = drain(client)
    assert _shape(items) == [
        ("search", "tool_call", "start", None),
        ("search", "llm_call", "point", "ok"),
        ("fetch", "tool_call", "point", "ok"),
        ("search", "tool_call", "end", "unset"),
    ]
    point = spans(items)[1]
    assert point["output"] == "x"
    assert point["attributes"] == {"log_event.type": "llm_response"}
    assert point["start_time"]


def test_other_events_are_points(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.log_event("agent_decision", "plan", input={"next": "search"})
        trace.log_event("retry", "again")
        trace.log_event("thought", "musing", attributes={"k": 1})
    items = drain(client)
    assert _shape(items) == [
        ("plan", "agent_decision", "point", "ok"),
        ("again", "retry", "point", "ok"),
        ("musing", "custom", "point", "ok"),
    ]
    assert spans(items)[0]["input"] == {"next": "search"}
    assert spans(items)[2]["attributes"] == {"log_event.type": "thought", "k": 1}


def test_a_closed_call_is_not_closed_twice(client: AgentOps) -> None:
    with client.trace(agent_name="a") as trace:
        trace.log_event("tool_call", "t")
        trace.log_event("tool_result", "t")
        trace.log_event("tool_result", "t")
    assert _shape(drain(client)) == [
        ("t", "tool_call", "start", None),
        ("t", "tool_call", "end", "ok"),
        ("t", "tool_call", "point", "ok"),
    ]
