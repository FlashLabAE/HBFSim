"""Published model shapes and the bytes they imply.

Every field of a shape is copied from the model's own ``config.json`` (its URL
is on the shape). Parameter counts, weight bytes and KV bytes are derived, and
``tests/python/test_workload_catalog.py`` checks them against the published
model sizes. Norms, biases and draft heads are left out: together they are far
below one percent of any of these models.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelShape:
    """A transformer as its configuration file describes it."""

    name: str
    config_url: str
    layers: int
    hidden: int
    heads: int
    kv_heads: int
    head_dim: int
    ffn: int
    vocab: int
    # Mixture of experts: layers after the first ``dense_layers`` replace the
    # dense FFN with ``experts`` routed experts. Zero experts = a dense model.
    dense_layers: int = 0
    experts: int = 0
    experts_per_token: int = 0
    shared_experts: int = 0
    expert_ffn: int = 0
    # Multi-head latent attention (DeepSeek). Zero ranks = grouped-query attention.
    q_rank: int = 0
    kv_rank: int = 0
    qk_nope_dim: int = 0
    qk_rope_dim: int = 0
    v_dim: int = 0

    @property
    def moe_layers(self) -> int:
        return self.layers - self.dense_layers if self.experts else 0

    @property
    def attention_params(self) -> int:
        """Projection weights of one layer's attention."""

        if self.kv_rank:
            qk_dim = self.qk_nope_dim + self.qk_rope_dim
            return (
                self.hidden * self.q_rank + self.q_rank * self.heads * qk_dim
                + self.hidden * (self.kv_rank + self.qk_rope_dim)
                + self.kv_rank * self.heads * (self.qk_nope_dim + self.v_dim)
                + self.heads * self.v_dim * self.hidden
            )
        return 2 * self.hidden * self.head_dim * (self.heads + self.kv_heads)

    @property
    def expert_params(self) -> int:
        """One gated expert (three matrices)."""

        return 3 * self.hidden * self.expert_ffn

    @property
    def routed_params(self) -> int:
        """All routed experts of the model."""

        return self.moe_layers * self.experts * self.expert_params

    @property
    def params(self) -> int:
        dense = (self.layers - self.moe_layers) * 3 * self.hidden * self.ffn
        moe = self.moe_layers * (
            self.shared_experts * self.expert_params + self.hidden * self.experts)
        embeddings = 2 * self.vocab * self.hidden
        return self.layers * self.attention_params + dense + moe + self.routed_params + embeddings

    @property
    def active_params(self) -> int:
        """Weights one token is multiplied with: everything but the unused experts."""

        used = self.moe_layers * self.experts_per_token * self.expert_params
        return self.params - self.routed_params + used - self.vocab * self.hidden

    @property
    def kv_values_per_token(self) -> int:
        """Numbers cached per token over all layers."""

        per_layer = (self.kv_rank + self.qk_rope_dim if self.kv_rank
                     else 2 * self.kv_heads * self.head_dim)
        return self.layers * per_layer

    def distinct_experts(self, tokens: float) -> float:
        """Expected distinct experts per layer when ``tokens`` tokens route at once.

        Assumes uniform, independent routing, which maximises the count. Real
        routers are skewed and touch fewer.
        """

        return self.experts * (1.0 - (1.0 - self.experts_per_token / self.experts) ** tokens)

    def forward_flops(self, tokens: float, context: float) -> float:
        """Operations to push ``tokens`` tokens through, each attending to ``context``."""

        attention = 4.0 * self.layers * self.heads * self.head_dim * context
        return tokens * (2.0 * self.active_params + attention)


_HF = "https://huggingface.co"

MODELS: dict[str, ModelShape] = {
    shape.name: shape for shape in (
        ModelShape(
            "deepseek-v3", f"{_HF}/deepseek-ai/DeepSeek-V3/raw/main/config.json",
            layers=61, hidden=7168, heads=128, kv_heads=128, head_dim=128, ffn=18432, vocab=129280,
            dense_layers=3, experts=256, experts_per_token=8, shared_experts=1, expert_ffn=2048,
            q_rank=1536, kv_rank=512, qk_nope_dim=128, qk_rope_dim=64, v_dim=128,
        ),
        ModelShape(
            "qwen3-235b", f"{_HF}/Qwen/Qwen3-235B-A22B-Instruct-2507/raw/main/config.json",
            layers=94, hidden=4096, heads=64, kv_heads=4, head_dim=128, ffn=12288, vocab=151936,
            experts=128, experts_per_token=8, expert_ffn=1536,
        ),
        ModelShape(
            "llama-3.1-405b", f"{_HF}/unsloth/Meta-Llama-3.1-405B-Instruct-bnb-4bit/raw/main/config.json",
            layers=126, hidden=16384, heads=128, kv_heads=8, head_dim=128, ffn=53248, vocab=128256,
        ),
        ModelShape(
            "llama-3.1-70b", f"{_HF}/unsloth/Meta-Llama-3.1-70B-Instruct/raw/main/config.json",
            layers=80, hidden=8192, heads=64, kv_heads=8, head_dim=128, ffn=28672, vocab=128256,
        ),
        ModelShape(
            "llama-3.1-8b", f"{_HF}/unsloth/Meta-Llama-3.1-8B-Instruct/raw/main/config.json",
            layers=32, hidden=4096, heads=32, kv_heads=8, head_dim=128, ffn=14336, vocab=128256,
        ),
    )
}
