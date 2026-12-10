"""Budget forcing for thinking models (ProviderLLM._chat_budget), with a fake OpenAI client."""

from types import SimpleNamespace as NS

from beliefgraph.llm import ProviderLLM


class FakeCompletions:
    def __init__(self, first_content, first_finish, answer_in_reasoning=False):
        self.first = (first_content, first_finish)
        self.answer_in_reasoning = answer_in_reasoning
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        usage = NS(prompt_tokens=100, completion_tokens=kw["max_tokens"])
        if len(self.calls) == 1:
            msg = NS(content=self.first[0], reasoning_content="step one; step two", model_extra={})
            return NS(choices=[NS(message=msg, finish_reason=self.first[1])], usage=usage)
        if self.answer_in_reasoning:  # what vLLM's reasoning parser actually returns
            msg = NS(content=None, model_extra={"reasoning": '\n\n{"m1": "keep"}'})
        else:
            msg = NS(content='{"m1": "keep"}', reasoning_content=None, model_extra={})
        return NS(choices=[NS(message=msg, finish_reason="stop")], usage=NS(prompt_tokens=150, completion_tokens=20))


def make(first_content, first_finish, answer_in_reasoning=False):
    comp = FakeCompletions(first_content, first_finish, answer_in_reasoning)
    llm = ProviderLLM("modal", "m", NS(chat=NS(completions=comp)), max_output_tokens=8000, thinking=True,
                      thinking_budget=4000)
    return llm, comp


def test_answer_within_budget_is_returned_as_is():
    llm, comp = make('{"m1": "withdraw"}', "stop")
    assert llm._chat("sys", "msg") == ('{"m1": "withdraw"}', {"input_tokens": 100, "output_tokens": 4000, "forced": False})
    assert len(comp.calls) == 1 and comp.calls[0]["max_tokens"] == 4000


def test_truncated_reasoning_is_closed_and_answer_forced():
    llm, comp = make(None, "length")
    text, usage = llm._chat("sys", "msg")
    assert text == '{"m1": "keep"}' and usage["forced"] and usage["output_tokens"] == 4020
    second = comp.calls[1]
    assert second["messages"][-1] == {"role": "assistant", "content": "<think>\nstep one; step two\n</think>\n\n"}
    assert second["extra_body"]["continue_final_message"] and not second["extra_body"]["add_generation_prompt"]
    assert second["max_tokens"] == 4000


def test_forced_answer_filed_under_reasoning_is_recovered():
    llm, _ = make(None, "length", answer_in_reasoning=True)
    assert llm._chat("sys", "msg")[0] == '{"m1": "keep"}'
