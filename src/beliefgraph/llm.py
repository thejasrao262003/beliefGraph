"""LLM providers for BeliefGraph. Each provider is a callable ``(system, message, note) -> text``
that records token usage, so BeliefGraph runs on whichever key you have:

    llm = make_llm("anthropic")                    # ANTHROPIC_API_KEY, default claude-opus-5-5
    llm = make_llm("openai", model="<model id>")   # OPENAI_API_KEY
    llm = make_llm("gemini", model="<model id>")   # GEMINI_API_KEY or GOOGLE_API_KEY
    llm = make_llm("lyzr", model="anthropic/claude-opus-5-5")  # LYZR_API_KEY, with a spend guard
    llm = make_llm("xai", model="<grok model id>")  # any OpenAI-compatible provider below
    llm = make_llm("openai-compatible", model="m", base_url="http://host/v1", api_key=...)

Anthropic, OpenAI and Gemini use their native SDKs. Every other provider in
``OPENAI_COMPATIBLE`` (xAI Grok, DeepSeek, Mistral, Groq, Together, Fireworks, OpenRouter,
Perplexity, local Ollama) speaks the OpenAI Chat Completions protocol and goes through the
OpenAI SDK with that provider's base URL and key. Model ids are always passed explicitly
for these: catalogues change too often to hard-code defaults.

SDKs are optional extras (``beliefbench[anthropic]``, ``[openai]``, ``[gemini]``) and are
imported only when their provider is used. Tests pass a fake ``client``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MODELS = {"anthropic": "claude-opus-5-5", "lyzr": "anthropic/claude-opus-5-5"}
# provider -> (base URL, API-key env var or None for keyless local servers)
OPENAI_COMPATIBLE = {
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "together": ("https://api.together.xyz/v1", "TOGETHER_API_KEY"),
    "fireworks": ("https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "perplexity": ("https://api.perplexity.ai", "PERPLEXITY_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None),
    "modal": (None, "BELIEFGRAPH_VLLM_KEY"),  # self-hosted vLLM on Modal (deploy/modal_qwen.py); URL in BELIEFGRAPH_VLLM_URL
    "openai-compatible": (None, "OPENAI_COMPATIBLE_API_KEY"),  # any other server: pass base_url
}
KEY_ENV = {"anthropic": ("ANTHROPIC_API_KEY",), "openai": ("OPENAI_API_KEY",),
           "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "lyzr": ("LYZR_API_KEY",),
           **{p: ((env,) if env else ()) for p, (_, env) in OPENAI_COMPATIBLE.items()}}
PROVIDERS = sorted(KEY_ENV)
# Claude models on which the server-side refusal fallback ("default" routing) is available.
_FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


# Self-hosted servers (vLLM, Ollama) honour a per-request sampling seed.
SEEDED = {"modal", "ollama", "openai-compatible"}


def _seed(note: str) -> int:
    import hashlib

    return int(hashlib.sha256(note.encode()).hexdigest()[:8], 16) & 0x7FFFFFFF


def _reasoning(msg: Any) -> str:
    """Reasoning text of a vLLM chat message ("reasoning" in newer servers, "reasoning_content" before)."""
    extra = getattr(msg, "model_extra", None) or {}
    for k in ("reasoning", "reasoning_content"):
        v = getattr(msg, k, None) or extra.get(k)
        if v:
            return v
    return ""


class RefusalError(RuntimeError):
    """The model declined the request."""


@dataclass
class ProviderLLM:
    provider: str
    model: str
    client: Any = None
    max_output_tokens: int = 16_000
    effort: str | None = "high"  # Anthropic: graph building is reasoning-heavy
    fallbacks: bool = True  # Anthropic: server-side refusal fallback (served model is recorded)
    thinking: bool | None = None  # self-hosted Qwen-style chat templates: False answers without thinking
    json_mode: bool = False  # OpenAI-compatible servers: constrain the answer to valid JSON
    # Budget forcing (s1, Muennighoff et al. 2025): with thinking on, reason for at most this many
    # tokens; if the answer has not started, close the reasoning and let the model answer.
    thinking_budget: int | None = None
    usage: list[dict] = field(default_factory=list)

    def __call__(self, system: str, message: str, note: str = "") -> str:
        if self.provider in SEEDED:  # self-hosted: a seed per call name makes each sample reproducible
            text, usage = self._cold_start_retry(lambda: self._chat(system, message, seed=_seed(note)))
        else:
            method = "_chat" if self.provider in OPENAI_COMPATIBLE else f"_{self.provider}"
            text, usage = getattr(self, method)(system, message)
        self.usage.append({"note": note, "model": self.model, **usage})
        return text

    @staticmethod
    def _cold_start_retry(fn, wait_s: int = 900):
        """A scaled-to-zero self-hosted server answers 503 (or refuses connections) while it
        boots: wait it out instead of failing the run."""
        import time

        import openai

        deadline = time.monotonic() + wait_s
        while True:
            try:
                return fn()
            except (openai.InternalServerError, openai.APIConnectionError) as e:
                boot = isinstance(e, openai.APIConnectionError) or "503" in str(e) or "no upstreams" in str(e)
                if not boot or time.monotonic() > deadline:
                    raise
                time.sleep(15)

    def _anthropic(self, system: str, message: str) -> tuple[str, dict]:
        kwargs: dict[str, Any] = {"model": self.model, "max_tokens": self.max_output_tokens, "system": system,
                                  "messages": [{"role": "user", "content": message}]}
        if self.effort:
            kwargs["output_config"] = {"effort": self.effort}
        if self.fallbacks and self.model in _FALLBACK_MODELS:
            resp = self.client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                                                    **kwargs)
        else:
            resp = self.client.messages.create(**kwargs)
        if resp.stop_reason == "refusal":
            raise RefusalError(f"{self.model} declined: {getattr(resp, 'stop_details', None)}")
        text = "".join(b.text for b in resp.content if b.type == "text")
        return text, {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens,
                      "served_by": getattr(resp, "model", self.model), "stop_reason": resp.stop_reason}

    def _openai(self, system: str, message: str) -> tuple[str, dict]:
        resp = self.client.responses.create(model=self.model, instructions=system, input=message,
                                            max_output_tokens=self.max_output_tokens)
        u = resp.usage
        return resp.output_text, {"input_tokens": getattr(u, "input_tokens", None),
                                  "output_tokens": getattr(u, "output_tokens", None)}

    @property
    def supports_choice_probs(self) -> bool:
        return self.provider in OPENAI_COMPATIBLE

    def choice_probs(self, system: str, message: str, prefill: str, labels: str, note: str = "") -> dict[str, float]:
        """Probability of each one-token label right after ``prefill`` (the start of the assistant's
        answer), from one forward pass: {label: probability} over the labels found in the top 20.
        OpenAI-compatible servers only (vLLM continues the prefilled assistant message)."""
        import math

        extra = {"continue_final_message": True, "add_generation_prompt": False}
        if self.thinking is not None:
            extra["chat_template_kwargs"] = {"enable_thinking": self.thinking}
        resp = self._cold_start_retry(lambda: self.client.chat.completions.create(
            model=self.model, max_tokens=1, logprobs=True, top_logprobs=20, temperature=0,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": message},
                      {"role": "assistant", "content": prefill}], extra_body=extra))
        out: dict[str, float] = {}
        for t in resp.choices[0].logprobs.content[0].top_logprobs:
            k = t.token.strip()
            if len(k) == 1 and k in labels:
                out[k] = out.get(k, 0.0) + math.exp(t.logprob)
        u = resp.usage
        self.usage.append({"note": note, "model": self.model, "input_tokens": getattr(u, "prompt_tokens", None),
                           "output_tokens": getattr(u, "completion_tokens", None)})
        return out

    def _chat(self, system: str, message: str, seed: int | None = None) -> tuple[str, dict]:
        """OpenAI Chat Completions protocol (xAI, DeepSeek, Mistral, Groq, ... , Ollama)."""
        if self.thinking and self.thinking_budget:
            return self._chat_budget(system, message, seed)
        resp = self.client.chat.completions.create(
            model=self.model, max_tokens=self.max_output_tokens,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": message}],
            **({"seed": seed} if seed is not None else {}),
            **({"extra_body": {"chat_template_kwargs": {"enable_thinking": self.thinking}}}
               if self.thinking is not None else {}),
            **({"response_format": {"type": "json_object"}} if self.json_mode else {}))
        choice = resp.choices[0]
        if getattr(choice, "finish_reason", None) == "content_filter":
            raise RefusalError(f"{self.provider}/{self.model} filtered the response")
        u = resp.usage
        return choice.message.content or "", {"input_tokens": getattr(u, "prompt_tokens", None),
                                               "output_tokens": getattr(u, "completion_tokens", None)}

    def _chat_budget(self, system: str, message: str, seed: int | None) -> tuple[str, dict]:
        """Thinking capped at ``thinking_budget`` tokens (vLLM with a reasoning parser)."""
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": message}]
        common = {"model": self.model, **({"seed": seed} if seed is not None else {})}
        resp = self.client.chat.completions.create(
            max_tokens=self.thinking_budget, messages=msgs,
            extra_body={"chat_template_kwargs": {"enable_thinking": True}}, **common)
        choice, u = resp.choices[0], resp.usage
        usage = {"input_tokens": getattr(u, "prompt_tokens", None), "output_tokens": getattr(u, "completion_tokens", None),
                 "forced": False}
        if choice.message.content and choice.finish_reason != "length":
            return choice.message.content, usage
        msg = choice.message
        reasoning, partial = _reasoning(msg), msg.content or ""
        prefill = f"<think>\n{reasoning.strip()}\n</think>\n\n{partial}"
        resp2 = self.client.chat.completions.create(
            max_tokens=max(256, self.max_output_tokens - self.thinking_budget),
            messages=msgs + [{"role": "assistant", "content": prefill}],
            extra_body={"chat_template_kwargs": {"enable_thinking": True}, "continue_final_message": True,
                        "add_generation_prompt": False}, **common)
        u2 = resp2.usage
        usage["input_tokens"] = (usage["input_tokens"] or 0) + (getattr(u2, "prompt_tokens", None) or 0)
        usage["output_tokens"] = (usage["output_tokens"] or 0) + (getattr(u2, "completion_tokens", None) or 0)
        usage["forced"] = True
        # vLLM's reasoning parser sees no closing tag in the continuation, so it files the
        # forced answer under "reasoning" rather than "content"
        c2 = resp2.choices[0].message
        return partial + ((c2.content or "") or _reasoning(c2)).strip(), usage

    def _gemini(self, system: str, message: str) -> tuple[str, dict]:
        from google.genai import types

        resp = self.client.models.generate_content(
            model=self.model, contents=message,
            config=types.GenerateContentConfig(system_instruction=system, max_output_tokens=self.max_output_tokens))
        u = resp.usage_metadata
        out = (getattr(u, "candidates_token_count", 0) or 0) + (getattr(u, "thoughts_token_count", 0) or 0)
        return resp.text or "", {"input_tokens": getattr(u, "prompt_token_count", None), "output_tokens": out}

    def _lyzr(self, system: str, message: str) -> tuple[str, dict]:
        # One guarded Lyzr agent per system prompt (an agent's instructions are fixed).
        agents = self.client["agents"]
        if system not in agents:
            from beliefbench.render.lyzr_client import LyzrRenderer

            agents[system] = LyzrRenderer(self.client["guard"], temperature=None, prompt_version="beliefgraph",
                                          system_prompt=system, agent_name="beliefgraph", role="Belief graph builder",
                                          goal="Build and revise an assistant's belief dependency graph as strict JSON.")
        text, meta = agents[system].call(message)
        usage = meta.get("usage") or {}
        return text, {"input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                      "est_usd": meta.get("est_usd")}

    def close(self) -> None:
        if self.provider == "lyzr":
            for agent in self.client["agents"].values():
                agent.close()


def _key(provider: str, api_key: str | None) -> str:
    if api_key:
        return api_key
    if not KEY_ENV[provider]:
        return "not-needed"  # keyless local server (Ollama)
    for name in KEY_ENV[provider]:
        if os.environ.get(name):
            return os.environ[name]
    raise RuntimeError(f"{provider}: set {' or '.join(KEY_ENV[provider])} or pass api_key")


def make_llm(provider: str, model: str | None = None, api_key: str | None = None, client: Any = None,
             budget_usd: float = 5.0, max_calls: int = 200, base_url: str | None = None, **opts) -> ProviderLLM:
    """A BeliefGraph LLM for ``provider`` (see ``PROVIDERS``)."""
    if provider not in KEY_ENV:
        raise ValueError(f"unknown provider {provider!r}; choose from {PROVIDERS}")
    model = model or DEFAULT_MODELS.get(provider)
    if not model:
        raise ValueError(f"{provider}: pass model=<model id>")
    if client is None:
        if provider in OPENAI_COMPATIBLE:
            import openai

            url = base_url or OPENAI_COMPATIBLE[provider][0] or (
                os.environ.get("BELIEFGRAPH_VLLM_URL") if provider == "modal" else None)
            if not url:
                raise ValueError(f"{provider}: pass base_url=<server URL>")
            # whole-store baselines on self-hosted servers can take several minutes per call
            client = openai.OpenAI(api_key=_key(provider, api_key), base_url=url,
                                   timeout=float(os.environ.get("BELIEFGRAPH_REQUEST_TIMEOUT") or (1800 if provider in SEEDED else 600)))
        elif provider == "anthropic":
            import anthropic

            client = anthropic.Anthropic(api_key=_key(provider, api_key))
        elif provider == "openai":
            import openai

            client = openai.OpenAI(api_key=_key(provider, api_key))
        elif provider == "gemini":
            from google import genai

            client = genai.Client(api_key=_key(provider, api_key))
        else:  # lyzr: the Studio reads LYZR_API_KEY itself; a hard spend cap guards every call
            from beliefbench.render.lyzr_client import SpendGuard

            _key(provider, api_key)
            client = {"guard": SpendGuard(budget_usd=budget_usd, max_calls=max_calls, model=model), "agents": {}}
    return ProviderLLM(provider, model, client, **opts)
