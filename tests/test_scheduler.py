from mttranslation.scheduler import AIMD, actual_usage, classify, event_records


def test_backpressure_and_no_fake_tokens():
    aimd = AIMD(10, 2, 16)
    assert aimd.observe({"code": "limit"}, backlog=True) == 5
    assert aimd.observe({"code": "timeout"}, backlog=True) == 2
    assert aimd.observe({"code": "transport"}, backlog=True) == 2
    assert actual_usage(None) == {}
    assert actual_usage({"output_tokens": 0, "unspecified": 4, "input_tokens": "10"}) == {"output_tokens": 0}
    assert classify("provider returned status 429") == "limit"
    assert classify("stream disconnected") == "transport"


def test_provider_events_are_parsed():
    stream = b'{"type":"turn.started"}\nnoise\n{"type":"turn.completed","usage":{"output_tokens":5}}\n'
    assert [event["type"] for event in event_records(stream)] == ["turn.started", "turn.completed"]
