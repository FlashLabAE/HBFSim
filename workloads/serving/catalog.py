"""LLM-serving workloads that put a real capacity demand on one package.

Each entry states one step of a published serving situation with real model
shapes, request lengths and latency targets. Numbers with a public source
carry it; the rest are listed as assumptions and are parameters, so a study
can vary them. The catalog deliberately includes workloads that HBF does not
help, because a tool that always answers "HBF" answers nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Mapping

from workloads.serving.demand import DataGroup, Demand
from workloads.serving.models import MODELS, ModelShape


@dataclass(frozen=True)
class Parameter:
    default: Any
    help: str


@dataclass(frozen=True)
class Source:
    claim: str
    url: str


def resolve(parameters: Mapping[str, Parameter], overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Defaults plus overrides, converted to each default's type.

    Override names may use dashes for underscores, as on the command line.
    """

    values = {name: parameter.default for name, parameter in parameters.items()}
    for key, value in (overrides or {}).items():
        name = str(key).replace("-", "_")
        if name not in values:
            raise ValueError(f"unknown parameter {key!r}; choose from {', '.join(values)}")
        values[name] = _convert(name, value, values[name])
    return values


def _convert(name: str, value: Any, default: Any) -> Any:
    if isinstance(default, str):
        return str(value)
    whole = isinstance(default, int)
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number) or number < 0 or (whole and number != int(number)):
        raise ValueError(f"{name} must be a non-negative {'whole ' if whole else ''}number, got {value!r}")
    return int(number) if whole else number


@dataclass(frozen=True)
class Workload:
    """A named workload: parameters in, one step's :class:`Demand` out."""

    name: str
    summary: str
    question: str
    parameters: Mapping[str, Parameter]
    builder: Callable[..., Demand]
    sources: tuple[Source, ...]
    assumptions: tuple[str, ...] = ()

    def demand(self, overrides: Mapping[str, Any] | None = None) -> Demand:
        return self.builder(**resolve(self.parameters, overrides))


def _model(name: str) -> ModelShape:
    try:
        return MODELS[name]
    except KeyError:
        raise ValueError(f"unknown model {name!r}; choose from {', '.join(MODELS)}") from None


def _weight_groups(shape: ModelShape, tokens: float, weight_bits: float) -> tuple[DataGroup, ...]:
    """Weights one forward pass over ``tokens`` tokens reads.

    Attention, dense and shared weights are read once per pass whatever the
    batch. Routed experts are read only where some token selects them.
    """

    size = weight_bits / 8.0
    always = (shape.params - shape.routed_params) * size
    if not shape.experts:
        return (DataGroup("weights", always, read_bytes=always),)
    routed = shape.routed_params * size
    used = shape.distinct_experts(tokens) / shape.experts
    return (
        DataGroup("shared weights", always, read_bytes=always),
        DataGroup("experts", routed, read_bytes=routed * used),
    )


def _decode(model: str, batch: int, input_tokens: int, output_tokens: int, target_ms: float,
            weight_bits: float, kv_bits: float, *, source: str) -> Demand:
    """One decode iteration of a continuously batched model."""

    shape = _model(model)
    kv_token = shape.kv_values_per_token * kv_bits / 8.0
    # Continuous batching mixes sequences of every age, half way on average.
    context = input_tokens + output_tokens / 2.0
    kv = DataGroup(
        "KV cache", batch * (input_tokens + output_tokens) * kv_token,
        read_bytes=batch * context * kv_token, write_bytes=batch * kv_token,
        mutable=True, pinned=True,
    )
    return Demand(
        title=f"{model} decode, {batch} sequences of {input_tokens + output_tokens:,} tokens",
        step="decode iteration", unit="tokens", units_per_step=batch, phases=shape.layers,
        data=(kv, *_weight_groups(shape, batch, weight_bits)),
        flops=shape.forward_flops(batch, context), target_ms=target_ms, target_source=source,
    )


def _moe_decode(**p: Any) -> Demand:
    return _decode(**p, source="MLPerf Inference v5.1, DeepSeek-R1 server: 99th percentile TPOT")


def _dense_decode(**p: Any) -> Demand:
    return _decode(**p, source="MLPerf Inference v5.0, Llama 3.1 405B server: 99th percentile TPOT")


def _long_context(model: str, contexts: int, active: int, context_tokens: int, queries: int,
                  target_ms: float, weight_bits: float, kv_bits: float) -> Demand:
    shape = _model(model)
    if active > contexts:
        raise ValueError(f"active ({active}) exceeds contexts ({contexts})")
    per_context = context_tokens * shape.kv_values_per_token * kv_bits / 8.0
    tokens = active * queries
    return Demand(
        title=f"{model} decode over {active} of {contexts} shared {context_tokens:,}-token contexts, "
              f"{queries} queries each",
        step="decode iteration", unit="tokens", units_per_step=tokens, phases=shape.layers,
        data=(
            DataGroup("contexts in use", active * per_context,
                      read_bytes=active * per_context, mutable=True),
            DataGroup("other contexts", (contexts - active) * per_context, mutable=True),
            *_weight_groups(shape, tokens, weight_bits),
        ),
        flops=shape.forward_flops(tokens, context_tokens), target_ms=target_ms,
        target_source="HBFCostSim (arXiv 2612.03685): 95th percentile TPOT for long inputs",
    )


def _model_switch(model: str, models: int, prompt_tokens: int, requests_per_second: float,
                  target_ms: float, weight_bits: float) -> Demand:
    shape = _model(model)
    size = shape.params * weight_bits / 8.0
    return Demand(
        title=f"first token from one of {models} idle {model} models",
        step="first forward pass", unit="requests", units_per_step=1, phases=shape.layers,
        data=(DataGroup("model weights", models * size, read_bytes=size),),
        flops=shape.forward_flops(prompt_tokens, prompt_tokens / 2.0), target_ms=target_ms,
        target_source="MLPerf Inference, Llama 2 70B server: 99th percentile TTFT",
        steps_per_second=requests_per_second,
    )


def _paused_sessions(model: str, turns_per_second: float, turn_gap_s: float, decoding: int, resumed: int,
                     context_tokens: int, append_tokens: int, output_tokens: int, target_ms: float,
                     weight_bits: float, kv_bits: float) -> Demand:
    shape = _model(model)
    if resumed < 1:
        raise ValueError("resumed must be at least 1")
    # Little's law: the sessions that wait are the arrival rate times the wait.
    paused = max(float(resumed), turns_per_second * turn_gap_s)
    kv_token = shape.kv_values_per_token * kv_bits / 8.0
    fresh = append_tokens + output_tokens
    weights = shape.params * weight_bits / 8.0
    return Demand(
        title=f"{resumed} of {paused:.0f} paused {model} sessions resume, "
              f"{context_tokens:,} tokens of context each",
        step="resume", unit="turns", units_per_step=resumed, phases=shape.layers,
        data=(
            DataGroup("KV of decoding sessions", decoding * (context_tokens + fresh) * kv_token,
                      mutable=True, pinned=True),
            DataGroup("weights", weights, read_bytes=weights),
            DataGroup("KV of paused sessions", paused * context_tokens * kv_token,
                      read_bytes=resumed * context_tokens * kv_token,
                      write_bytes=resumed * fresh * kv_token, mutable=True),
        ),
        flops=shape.forward_flops(resumed * append_tokens, context_tokens), target_ms=target_ms,
        target_source="MLPerf Inference v5.0, Llama 2 70B interactive: 99th percentile TTFT",
        steps_per_second=turns_per_second / resumed,
    )


def _chat_kv_pool(model: str, requests_per_second: float, input_tokens: int, output_tokens: int,
                  hit_rate: float, pool_tb: float, target_ms: float, weight_bits: float,
                  kv_bits: float) -> Demand:
    shape = _model(model)
    if not 0.0 <= hit_rate <= 1.0:
        raise ValueError("hit_rate must be between 0 and 1")
    kv_token = shape.kv_values_per_token * kv_bits / 8.0
    weights = shape.params * weight_bits / 8.0
    missed = (1.0 - hit_rate) * input_tokens
    return Demand(
        title=f"{model} chat, every prompt's KV kept in a {pool_tb:g} TB prefix cache",
        step="prefill of one request", unit="requests", units_per_step=1, phases=shape.layers,
        data=(
            DataGroup("weights", weights, read_bytes=weights),
            DataGroup("KV pool", pool_tb * 1e12, read_bytes=hit_rate * input_tokens * kv_token,
                      write_bytes=(missed + output_tokens) * kv_token, mutable=True),
        ),
        flops=shape.forward_flops(missed, input_tokens / 2.0), target_ms=target_ms,
        target_source="MLPerf Inference, Llama 2 70B server: 99th percentile TTFT",
        steps_per_second=requests_per_second,
    )


def _small_chat(**p: Any) -> Demand:
    return _decode(**p, source="MLPerf Inference, Llama 3.1 8B conversational: TPOT")


_MLPERF_RULES = "https://github.com/mlcommons/inference_policies/blob/master/inference_rules.adoc"
_MLPERF_V50 = "https://mlcommons.org/2025/04/llm-inference-v5/"
_MLPERF_V51 = "https://mlcommons.org/2025/09/deepseek-inference-5-1/"
_AEGAEON = "https://doi.org/10.1145/3731569.3764815"
_DUALPATH = "https://arxiv.org/abs/2602.21548"
_MOONCAKE = "https://github.com/kvcache-ai/Mooncake/tree/main/FAST25-release"

def _model_parameter(default: str) -> Parameter:
    return Parameter(default, f"one of {', '.join(MODELS)}")


_WEIGHT_BITS = Parameter(8.0, "bits per weight")
_KV_BITS = Parameter(16.0, "bits per cached KV number")

WORKLOADS: dict[str, Workload] = {
    workload.name: workload for workload in (
        Workload(
            "moe-decode",
            "Mixture-of-experts decode; most weights are experts that few tokens use",
            "Can one package serve a model whose experts do not fit in HBM?",
            {
                "model": _model_parameter("deepseek-v3"),
                "batch": Parameter(16, "sequences decoded together"),
                "input_tokens": Parameter(800, "prompt length"),
                "output_tokens": Parameter(3880, "generated length"),
                "target_ms": Parameter(80.0, "time per output token"),
                "weight_bits": _WEIGHT_BITS, "kv_bits": _KV_BITS,
            },
            _moe_decode,
            (
                Source("DeepSeek-V3 shape and FP8 weights", MODELS["deepseek-v3"].config_url),
                Source("DeepSeek-R1 server: 800 tokens in, 3,880 out on average, TPOT 80 ms", _MLPERF_V51),
            ),
            (
                "16 sequences per package",
                "tokens choose experts uniformly and independently, the most distinct experts possible",
            ),
        ),
        Workload(
            "dense-decode",
            "Dense decode at a large batch; every weight is read for every token",
            "Can one package serve a 405B dense model at a throughput batch size?",
            {
                "model": _model_parameter("llama-3.1-405b"),
                "batch": Parameter(32, "sequences decoded together"),
                "input_tokens": Parameter(9400, "prompt length"),
                "output_tokens": Parameter(680, "generated length"),
                "target_ms": Parameter(175.0, "time per output token"),
                "weight_bits": _WEIGHT_BITS, "kv_bits": _KV_BITS,
            },
            _dense_decode,
            (
                Source("Llama 3.1 405B shape", MODELS["llama-3.1-405b"].config_url),
                Source("Llama 3.1 405B server: 9,400 tokens in, 680 out on average, TPOT 175 ms", _MLPERF_V50),
            ),
            ("32 sequences per package", "weights quantized to 8 bits"),
        ),
        Workload(
            "long-context",
            "Decode over shared million-token contexts that stay resident",
            "Can queries share contexts whose KV cache is as large as the model?",
            {
                "model": _model_parameter("qwen3-235b"),
                "contexts": Parameter(4, "contexts kept resident"),
                "active": Parameter(2, "contexts being decoded over"),
                "context_tokens": Parameter(1_000_000, "tokens per context"),
                "queries": Parameter(8, "queries decoded together per context"),
                "target_ms": Parameter(200.0, "time per output token"),
                "weight_bits": _WEIGHT_BITS, "kv_bits": _KV_BITS,
            },
            _long_context,
            (
                Source("Qwen3-235B-A22B shape", MODELS["qwen3-235b"].config_url),
                Source("up to 1,010,000 tokens of context, for which the model card asks about 1000 GB "
                       "of GPU memory", "https://huggingface.co/Qwen/Qwen3-235B-A22B-Instruct-2507"),
                Source("batched attention over a shared prefix, so queries share its reads",
                       "https://arxiv.org/abs/2402.05099"),
                Source("200 ms TPOT target for long inputs (stated there for 32K tokens)",
                       "https://arxiv.org/abs/2612.03685"),
            ),
            (
                "four resident contexts, two in use, eight queries on each",
                "one read of a context's KV per iteration serves all queries on it",
            ),
        ),
        Workload(
            "model-switch",
            "A request for a model that is not in HBM, out of a pool of idle ones",
            "How many rarely used models can share a package without a slow first token?",
            {
                "model": _model_parameter("llama-3.1-70b"),
                "models": Parameter(20, "models kept resident"),
                "prompt_tokens": Parameter(1024, "prompt length"),
                "requests_per_second": Parameter(0.2, "requests that find their model cold"),
                "target_ms": Parameter(2000.0, "time to first token"),
                "weight_bits": _WEIGHT_BITS,
            },
            _model_switch,
            (
                Source("Llama 3.1 70B shape", MODELS["llama-3.1-70b"].config_url),
                Source("over 90% of a marketplace's models are rarely called: 17.7% of GPUs serve 1.35% "
                       "of requests, below 0.2 requests/s per GPU", _AEGAEON),
                Source("Llama 2 70B server TTFT 2 s", _MLPERF_V50),
            ),
            ("20 models of one shape", "prompts of 1,024 tokens"),
        ),
        Workload(
            "paused-sessions",
            "Boundary case: sessions waiting for their user keep their KV cache",
            "Where can the KV cache of paused sessions wait?",
            {
                "model": _model_parameter("llama-3.1-70b"),
                "turns_per_second": Parameter(2.0, "turns that arrive"),
                "turn_gap_s": Parameter(28.6, "seconds a session waits between two turns"),
                "decoding": Parameter(8, "sessions decoding, held in HBM"),
                "resumed": Parameter(4, "sessions that resume at the same moment"),
                "context_tokens": Parameter(32721, "tokens of context per session"),
                "append_tokens": Parameter(429, "tokens a turn appends"),
                "output_tokens": Parameter(176, "tokens a turn generates"),
                "target_ms": Parameter(450.0, "time to first token"),
                "weight_bits": _WEIGHT_BITS, "kv_bits": _KV_BITS,
            },
            _paused_sessions,
            (
                Source("Llama 3.1 70B shape", MODELS["llama-3.1-70b"].config_url),
                Source("coding agents average 32.7k tokens of context, append 429 and generate 176 "
                       "per turn", _DUALPATH),
                Source("28.6 s for a person to read an answer and type the next prompt (estimated there)",
                       "https://arxiv.org/abs/2402.01869"),
                Source("tool calls return in 0.9-1.9 s on average, so agents that wait on tools need "
                       "far less room", "https://arxiv.org/abs/2511.02230"),
                Source("Llama 2 70B interactive TTFT 450 ms", _MLPERF_V50),
            ),
            (
                "two turns per second, which eight decoding sessions can keep up with",
                "four resume at once: the 99th percentile of Poisson arrivals within one target time",
                "the context lengths were measured on another model and are applied to this one",
            ),
        ),
        Workload(
            "chat-kv-pool",
            "Counter-example: a prefix cache that writes more KV than it reads",
            "What happens to flash that absorbs every prompt's KV cache?",
            {
                "model": _model_parameter("llama-3.1-70b"),
                "requests_per_second": Parameter(3.34, "request rate"),
                "input_tokens": Parameter(12035, "prompt length"),
                "output_tokens": Parameter(343, "generated length"),
                "hit_rate": Parameter(0.45, "share of prompt tokens found in the pool"),
                "pool_tb": Parameter(1.5, "KV pool size in TB"),
                "target_ms": Parameter(2000.0, "time to first token"),
                "weight_bits": _WEIGHT_BITS, "kv_bits": _KV_BITS,
            },
            _chat_kv_pool,
            (
                Source("Llama 3.1 70B shape", MODELS["llama-3.1-70b"].config_url),
                Source("conversation trace: 12,031 requests in an hour, 12,035 tokens in and 343 out on "
                       "average", _MOONCAKE),
                Source("prefix hit rates of 38-52% on four production traces",
                       "https://arxiv.org/abs/2608.11668"),
                Source("Llama 2 70B server TTFT 2 s", _MLPERF_V50),
            ),
            ("the whole trace arrives at one package", "a 1.5 TB pool"),
        ),
        Workload(
            "small-chat",
            "Counter-example: a model that fits in HBM with room to spare",
            "Does a small model gain anything from HBF?",
            {
                "model": _model_parameter("llama-3.1-8b"),
                "batch": Parameter(128, "sequences decoded together"),
                "input_tokens": Parameter(2048, "prompt length"),
                "output_tokens": Parameter(128, "generated length"),
                "target_ms": Parameter(100.0, "time per output token"),
                "weight_bits": _WEIGHT_BITS, "kv_bits": _KV_BITS,
            },
            _small_chat,
            (
                Source("Llama 3.1 8B shape", MODELS["llama-3.1-8b"].config_url),
                Source("CNN/DailyMail summaries, at most 2,048 tokens in and 128 out, TPOT 100 ms", _MLPERF_RULES),
            ),
            ("128 sequences per package",),
        ),
    )
}
