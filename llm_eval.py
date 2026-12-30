"""
llm_eval.py — LLM trade evaluation with a 2-layer fallback over one provider.

LAYERS is the source of truth (grep LAYERS below); it holds exactly two
entries. Layers are tried in order; a layer is skipped when its API key is
unset or its circuit breaker is open:

  1. NVIDIA Bolt       (NVIDIA_API_KEY, integrate.api.nvidia.com)
  2. NVIDIA Lightning  (NVIDIA_API_KEY)

Groq layers were removed per operator directive (no longer a tier model
provider). Ollama local is deliberately not a layer.

Each call returns a dict:
  {"probability_of_net_profit": float (0-1), "confidence_hold_to_expiry": float (0-1),
   "reasoning": str, "layer": str, "model": str}

Returns None if every layer fails (caller decides fail-open vs fail-safe).
"""

import json
import logging
import math
import os
import re
import stat
import threading
import time
from typing import Optional, Dict, Any

import requests

import config

log = logging.getLogger("llm_eval")

# ── B9: output hygiene, fail-open streak alerting, calibration ledger ────────
# Other agents' content arrives through the shared inbox/checkpoint feed; it
# must never ride along in a prompt. Absolute balances are gone from the
# payload too — ratios only, and free text is length-limited with control
# characters stripped.
_TEXT_FIELD_LIMIT = 2000

_FAIL_OPEN_STREAK = 0
FAIL_OPEN_ALERT_HOOK = None  # overridable for tests; default logs an error

def _sanitize_text(value, limit=_TEXT_FIELD_LIMIT):
    """Strip control characters and cap length of a free-text field (B9)."""
    text = str(value if value is not None else "")
    text = "".join(c for c in text if ord(c) == 9 or ord(c) >= 32)
    return text[:limit]

def record_outcome(ticker, llm_prob, hold_conf, outcome_won, ts=None,
                   layers=None, candidate_class=None,
                   modifier=None, spread=None, override_taken=None,
                   veto_advisory=None, tested_prob=None):
    """Append one eval/outcome row to the calibration ledger (JSONL, B9).

    Feeds calibration_report(); a no-op on empty tickers. Callers book this
    at settlement time, when the outcome is known.

    layers: the consensus's per-layer [{"layer","model","prob","conf"}] values
    (LLM CONSENSUS POWERS, 2026-12-04). Recorded so a per-layer calibration
    (confidence vs correctness, arXiv 2609.26489) can be computed without a
    schema change; the JSONL row is the unit of that measurement.
    candidate_class: the class the candidate belonged to at eval time (e.g.
    "taker-yes-90"), the grouping a PICK/SELL calibration gate reads.
    modifier/spread/override_taken: the confidence delta applied to the trade,
    the per-layer disagreement, and whether the model-side override was taken.
    tested_prob (R1, review hb-vetorev-20261207): the probability the VETO's
    threshold was applied to on this row - the repo q when
    LLM_VETO_USE_REPO_Q substituted it, else llm_prob. Booked beside llm_prob
    so the veto's calibration population names the quantity its own decision
    used; without it a repo-q decision is booked beside the free-text number
    and the stated reversal condition can never be evaluated. Omitted when
    None, so pre-patch callers write exactly the rows they wrote.
    """
    try:
        prob = float(llm_prob)
        conf = float(hold_conf)
    except (TypeError, ValueError):
        return False
    row = {"ts": ts if ts is not None else time.time(),
           "ticker": str(ticker or ""),
           "llm_prob": prob, "hold_conf": conf,
           "outcome_won": bool(outcome_won)}
    if layers:
        row["layers"] = [
            {"layer": str(l.get("layer", "")),
             "model": str(l.get("model", "")),
             "prob": float(l.get("prob", 0.0)),
             "conf": float(l.get("conf", 0.0))}
            for l in layers if isinstance(l, dict)
        ]
    if candidate_class:
        row["candidate_class"] = str(candidate_class)
    # The modifier as applied, the layer disagreement, and whether the
    # model-side override was taken (LLM CONSENSUS POWERS, 2026-12-04). Paired
    # with outcome_won, these are the calibration hook: the row that decides
    # whether the modifier keeps its power and whether the override is sound.
    if modifier is not None:
        row["modifier"] = float(modifier)
    if spread is not None:
        row["spread"] = float(spread)
    if override_taken is not None:
        row["override_taken"] = bool(override_taken)
    # Whether the consensus VERDICT vetoed this trade and was recorded as
    # advisory (the trade proceeded at the modifier's size). Paired with
    # outcome_won it measures the veto the repo would have applied, so the
    # hard-veto option can be re-armed on evidence rather than on trust.
    if veto_advisory is not None:
        row["veto_advisory"] = bool(veto_advisory)
    # R1 (review hb-vetorev-20261207): the quantity the VETO actually tested
    # (repo q when LLM_VETO_USE_REPO_Q substituted it, else the free-text
    # value). Booked beside llm_prob so the veto's calibration population
    # names the quantity its own decision used; without it every post-patch row
    # pairs the free-text number with a decision made on the repo number and
    # the reversal condition can never be evaluated.
    if tested_prob is not None:
        try:
            tested = float(tested_prob)
        except (TypeError, ValueError):
            log.warning("calibration row skipped: tested_prob %r not a number", tested_prob)
            return False
        if not math.isfinite(tested):
            log.warning("calibration row refused: non-finite tested_prob %r", tested_prob)
            return False
        row["tested_prob"] = tested
    path = getattr(config, "LLM_CALIBRATION_FILE", "llm_calibration.jsonl")
    try:
        import fcntl
        with open(path, "a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.write(json.dumps(row) + "\n")
            f.flush()
        return True
    except OSError as e:
        log.warning("Could not write calibration ledger %s: %s", path, e)
        return False

def calibration_report(min_n=30):
    """Brier score + per-bucket hit rates over the calibration ledger (B9).

    Returns None when fewer than min_n rows exist or the file is unreadable —
    no claim of skill without data.
    """
    path = getattr(config, "LLM_CALIBRATION_FILE", "llm_calibration.jsonl")
    try:
        with open(path) as f:
            rows = [json.loads(line) for line in f if line.strip()]
    except OSError:
        return None
    probs = [(float(r["llm_prob"]), bool(r["outcome_won"])) for r in rows
             if isinstance(r, dict) and "llm_prob" in r]
    if len(probs) < min_n:
        return None
    brier = sum((p - (1.0 if won else 0.0)) ** 2 for p, won in probs) / len(probs)
    buckets = {}
    for p, won in probs:
        b = min(9, int(p * 10))
        n, hits = buckets.get(b, (0, 0))
        buckets[b] = (n + 1, hits + (1 if won else 0))
    return {"n": len(probs), "brier": round(brier, 6),
            "buckets": {str(k): {"n": v[0], "hit_rate": round(v[1] / v[0], 4)}
                        for k, v in sorted(buckets.items())}}

def calibration_beats_chance(min_n=30, max_brier=0.25):
    """True only when the ledger shows skill (n>=min_n, Brier<max_brier) (B9).

    Used to gate the LLM hold-to-expiry confidence override of take-profit:
    unvalidated LLM outputs must not steer exits.
    """
    report = calibration_report(min_n=min_n)
    return bool(report and report["brier"] < max_brier)

def _ledger_rows():
    """All calibration-ledger rows, or [] when the file is missing/unreadable."""
    path = getattr(config, "LLM_CALIBRATION_FILE", "llm_calibration.jsonl")
    try:
        with open(path) as f:
            return [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return []

def calibration_class_report(min_n=30):
    """Per-candidate-class calibration: {class: {"n","accuracy","brier"}}.

    Groups the ledger by candidate_class and reports the correctness rate
    (confidence paired with correctness, arXiv 2609.26489) for each class.
    Classes with fewer than min_n settled rows are omitted: no claim about a
    class without data. Empty dict when nothing is on file.
    """
    groups = {}
    for r in _ledger_rows():
        if not isinstance(r, dict) or "candidate_class" not in r:
            continue
        cls = str(r.get("candidate_class"))
        prob = r.get("llm_prob")
        if prob is None:
            continue
        won = bool(r.get("outcome_won"))
        n, hits, brier = groups.get(cls, (0, 0, 0.0))
        groups[cls] = (n + 1, hits + (1 if won else 0),
                       brier + (float(prob) - (1.0 if won else 0.0)) ** 2)
    out = {}
    for cls, (n, hits, brier) in groups.items():
        if n < min_n:
            continue
        out[cls] = {"n": n, "accuracy": round(hits / n, 4),
                    "brier": round(brier / n, 6)}
    return out

def calibration_class_ok(candidate_class, min_n=30, min_accuracy=0.5):
    """True only when a calibrated measurement for THIS class is on file.

    The documented gate for the PICK and SELL powers: with no calibration on
    file (no class rows, or fewer than min_n settled rows, or an accuracy not
    better than a coin flip) this returns False and the caller must stay inert
    and log why.
    """
    if not candidate_class:
        return False
    row = calibration_class_report(min_n=min_n).get(str(candidate_class))
    if not row:
        return False
    return bool(row["accuracy"] > min_accuracy)

def _fail_open_alert(streak):
    hook = FAIL_OPEN_ALERT_HOOK
    if callable(hook):
        hook(streak)
        return
    log.error("ALERT: LLM eval failed open %d times in a row (LLM_FAIL_OPEN_ALERT_STREAK) — "
              "the model is not evaluating; trades are going out unevaluated", streak)

# ── Timeout and retry config ─────────────────────────────────────────────────
# Uses config._env_int / config._env_float (deduped — do not redefine here).
REQUEST_TIMEOUT = config._env_int("LLM_REQUEST_TIMEOUT", 5)
MAX_RETRIES_PER_LAYER = config._env_int("LLM_MAX_RETRIES", 1)
BACKOFF_BASE = config._env_float("LLM_BACKOFF_BASE", 0.5)

def _resolve_api_key(env_key: str) -> str:
    """Return the API key from env, or from a protected file via <ENV_KEY>_FILE.

    Keeps secrets out of `.env`/source: set NVIDIA_API_KEY_FILE to a chmod-600
    file instead of pasting the key inline. Refuses to read files with
    world-readable permissions (mode & 0o077), matching local secret handling.
    """
    key = os.environ.get(env_key, "")
    if key:
        return key
    path = os.environ.get(f"{env_key}_FILE", "")
    if path:
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
            if mode & 0o077:
                log.warning(
                    "%s_FILE %s has insecure permissions (mode %o) — "
                    "refusing to read. Set chmod 600.", env_key, path, mode,
                )
                return ""
            return open(path).read().strip()
        except OSError as e:
            log.debug("Could not read %s_FILE (%s): %s", env_key, path, e)
    from pathlib import Path
    bw_file = Path.home() / ".secrets" / "bw" / f"{env_key.lower()}.json"
    if bw_file.exists():
        try:
            mode = stat.S_IMODE(os.stat(bw_file).st_mode)
            if not (mode & 0o077):
                data = json.loads(bw_file.read_text())
                val = data.get("value", "").strip()
                if val:
                    return val
        except (OSError, ValueError):
            pass
    return ""

# Aliases for backward compatibility and test harnesses
_load_key = _resolve_api_key
load_key = _resolve_api_key

# ── Vertex AI OAuth2 ADC token cache ─────────────────────────────────────────
_vertex_token_cache: dict[str, Any] = {"token": "", "expires_at": 0.0}
VERTEX_DEFAULT_ADC_PATH = os.path.expanduser(
    "~/.config/gcloud/application_default_credentials.json"
)

def _resolve_vertex_token() -> str:
    """Return a valid OAuth2 access token for Vertex AI using ADC refresh token.

    Reads GOOGLE_APPLICATION_CREDENTIALS or VERTEX_ADC_FILE (falling back to
    ~/.config/gcloud/application_default_credentials.json), exchanges the
    authorized_user refresh_token at https://oauth2.googleapis.com/token, and
    caches the short-lived access_token until 60s before expiry.
    """
    now = time.time()
    cached = _vertex_token_cache.get("token", "")
    if cached and now < _vertex_token_cache.get("expires_at", 0.0):
        return cached

    env_token = os.environ.get("VERTEX_ACCESS_TOKEN", "")
    if env_token:
        return env_token

    adc_path = (
        os.environ.get("VERTEX_ADC_FILE")
        or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        or VERTEX_DEFAULT_ADC_PATH
    )
    if not os.path.exists(adc_path):
        return ""

    try:
        mode = stat.S_IMODE(os.stat(adc_path).st_mode)
        if mode & 0o077:
            log.warning(
                "Vertex ADC file %s has insecure permissions (mode %o) — "
                "refusing to read. Set chmod 600.", adc_path, mode,
            )
            return ""
        with open(adc_path) as f:
            adc = json.load(f)
    except (OSError, ValueError) as e:
        log.debug("Could not read Vertex ADC (%s): %s", adc_path, e)
        return ""

    client_id = adc.get("client_id", "")
    client_secret = adc.get("client_secret", "")
    refresh_token = adc.get("refresh_token", "")
    if not (client_id and client_secret and refresh_token):
        return ""

    try:
        resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=min(10, REQUEST_TIMEOUT),
        )
        if resp.status_code != 200:
            log.debug("Vertex OAuth token refresh HTTP %s", resp.status_code)
            return ""
        data = resp.json()
        token = data.get("access_token", "")
        expires_in = float(data.get("expires_in", 3600))
        if token:
            _vertex_token_cache["token"] = token
            _vertex_token_cache["expires_at"] = now + max(60.0, expires_in - 60.0)
        return token
    except (requests.RequestException, ValueError) as e:
        log.debug("Vertex OAuth token refresh failed: %s", e)
        return ""

# ── Layer configurations ─────────────────────────────────────────────────────
# Each layer: (name, env_key, base_url, model, chat_path, auth_header_name)

LAYERS = [
    {
        "name": "nvidia_bolt",
        "env_key": "NVIDIA_API_KEY",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "nvidia/nemotron-3.5-bolt-e4b",
        "chat_path": "/chat/completions",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "max_tokens": 256,
        "free_models": [
            "nvidia/nemotron-3.5-bolt-e4b",
        ],
    },
    {
        "name": "nvidia_lightning",
        "env_key": "NVIDIA_API_KEY",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": "nvidia/nemotron-3.5-lightning-30b-a3b",
        "chat_path": "/chat/completions",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "max_tokens": 256,
        "extra_payload": {"chat_template_kwargs": {"enable_thinking": False}},
        "free_models": [
            "nvidia/nemotron-3.5-lightning-30b-a3b",
        ],
    },
]

# -- Layer ordering: measured latency, fastest first (2026-12-28) --
# Re-probed 2026-12-28 by Supervisor live API probe: nvidia_lightning with
# chat_template_kwargs.enable_thinking=False and max_tokens=256 returns HTTP
# 200 in 0.54s with clean JSON; nvidia_bolt hangs (15.18s TimeoutError).
# _ordered_layers() sorts by this table so a quorum is satisfied by the fast
# layer before a dead one is ever reached.
def _env_measured_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= 0.0 else default
    except ValueError:
        return default


LAYER_MEASURED_SECONDS = {
    "nvidia_lightning": _env_measured_seconds("LLM_NVIDIA_LIGHTNING_MEASURED_SECONDS", 0.54),
    "nvidia_bolt": _env_measured_seconds("LLM_NVIDIA_BOLT_MEASURED_SECONDS", 15.2),
}

def _ordered_layers():
    """LAYERS sorted by measured latency (fastest first), dead layers dropped.

    A layer whose circuit breaker is open or whose model rotation cooldown is
    active is dropped here rather than tried: the survivors carry the consensus.
    An unknown layer (no measurement yet) sorts last at the deadline value so a
    newly added layer cannot displace a known-fast one before it has evidence.
    """
    default = float(getattr(config, "LLM_EVAL_DEADLINE_SECONDS", 25.0))
    live = [l for l in LAYERS
            if not _is_circuit_open(l["name"])
            and not _is_model_in_rotation_cooldown(l["name"])]
    return sorted(live,
                  key=lambda l: LAYER_MEASURED_SECONDS.get(l["name"], default))


def consensus_modifier(avg_prob, layer_probs=None, gain=None, spread_max=None):
    """Confidence delta from a consensus verdict (LLM CONSENSUS POWERS).

    modifier = clamp(gain * 2 * (avg_prob - 0.5), -gain, +gain): a high
    consensus raises confidence, a low one lowers it. It is a BIAS for size
    and rank, never a permission signal.

    layer_probs is the per-layer probability list. When the layers disagree
    by more than spread_max the average carries no information, so the
    modifier is 0 and low_information is True (tagged for calibration).

    Returns {"modifier", "avg_prob", "spread", "low_information"}.
    """
    gain = float(gain if gain is not None
                 else getattr(config, "LLM_MODIFIER_GAIN", 0.5))
    spread_max = float(spread_max if spread_max is not None
                       else getattr(config, "LLM_MODIFIER_SPREAD_MAX", 0.25))
    probs = [float(p) for p in (layer_probs or []) if p is not None]
    spread = (max(probs) - min(probs)) if len(probs) >= 2 else 0.0
    try:
        avg = float(avg_prob)
    except (TypeError, ValueError):
        return {"modifier": 0.0, "avg_prob": None,
                "spread": round(spread, 4), "low_information": True}
    if spread >= spread_max:
        # Disagreement this wide is noise, not signal: no modifier either way.
        return {"modifier": 0.0, "avg_prob": round(avg, 4),
                "spread": round(spread, 4), "low_information": True}
    modifier = max(-gain, min(gain, gain * 2.0 * (avg - 0.5)))
    return {"modifier": round(modifier, 4), "avg_prob": round(avg, 4),
            "spread": round(spread, 4), "low_information": False}


def model_overrides_consensus(model_confidence, threshold=0.90):
    """True when the repo's own model evidence overrules a low consensus.

    model_confidence is the candidate's model win probability (the TradeSignal
    win_prob built from model.model_probability_from_market / the GBM inputs
    the maker/taker gates already use); threshold is
    config.LLM_MODEL_OVERRIDE_PROB. A sufficiently confident model signal
    means a low LLM consensus cannot block the trade - and the reverse is not
    granted: a high consensus never creates a trade the gates did not pass.
    """
    try:
        conf = float(model_confidence)
    except (TypeError, ValueError):
        return False
    return conf >= float(threshold)

# ── Circuit breaker for failing LLM layers ──
CIRCUIT_BREAKER_THRESHOLD = 5   # consecutive failures before skipping a layer (increased for stability)
# Cooldown should be <= LLM_EVAL_DEADLINE_SECONDS so a skipped layer can
# retry on the next cycle. Default 60s (increased from 25s for stability).
CIRCUIT_BREAKER_COOLDOWN = 60.0
_layer_failures: dict[str, int] = {}
_layer_skip_until: dict[str, float] = {}
# Track successful evaluations for functional activity detection
_layer_successes: dict[str, int] = {}
_layer_last_success: dict[str, float] = {}
# HTTP-200 responses whose content did not parse (a 200 with empty or
# chain-of-thought content). Counted as a layer FAILURE like a timeout or an
# error status: the breaker opens on it and the consensus proceeds on the
# survivors instead of blocking.
_layer_unparseable: dict[str, int] = {}

_VALID_LAYER_NAMES = {l["name"] for l in LAYERS}

# Tier 1 models (the primary models we rely on; others are fallbacks)
# groq_qwen removed per operator directive — no longer in LAYERS.
TIER_1_MODELS = {layer["name"] for layer in LAYERS if layer["name"] == "nvidia_bolt"}

def _tier1_failover_enabled() -> bool:
    """Return True if Tier 1 failover (circuit breaker + model rotation) is enabled.

    Controlled solely by LLM_TIER1_FAILOVER_ENABLED. When True, circuit
    breakers, model rotation cooldowns, and tier restoration all fire so a
    failed Tier 1 model is skipped and the consensus proceeds on survivors.

    LLM_TIER1_EXCLUDE_ORCHESTRATOR excludes the Orchestrator identity from
    Tier 1 membership at a higher level (config layer), not here.
    """
    return bool(getattr(config, "LLM_TIER1_FAILOVER_ENABLED", False))

def _is_circuit_open(layer_name: str) -> bool:
    """Return True if the layer is currently skipped due to repeated failures."""
    if not _tier1_failover_enabled():
        return False
    if layer_name not in _VALID_LAYER_NAMES:
        return False
    skip_until = _layer_skip_until.get(layer_name, 0.0)
    if skip_until <= 0:
        return False
    if time.time() >= skip_until:
        # Cooldown expired — reset and allow retry
        _layer_skip_until.pop(layer_name, None)
        _layer_failures.pop(layer_name, None)
        return False
    return True

def _record_layer_failure(layer_name: str) -> None:
    """Increment failure count; open circuit if threshold reached."""
    if not _tier1_failover_enabled():
        return
    if layer_name not in _VALID_LAYER_NAMES:
        return
    _layer_failures[layer_name] = _layer_failures.get(layer_name, 0) + 1
    if _layer_failures[layer_name] >= CIRCUIT_BREAKER_THRESHOLD:
        _layer_skip_until[layer_name] = time.time() + CIRCUIT_BREAKER_COOLDOWN
        log.warning(
            "LLM layer %s circuit opened — skipping for %.0fs after %d failures",
            layer_name, CIRCUIT_BREAKER_COOLDOWN, _layer_failures[layer_name],
        )

def _record_layer_success(layer_name: str) -> None:
    """Reset failure count on a successful call; track functional activity."""
    if layer_name not in _VALID_LAYER_NAMES:
        return
    if layer_name in _layer_failures:
        _layer_failures.pop(layer_name, None)
    if layer_name in _layer_skip_until:
        _layer_skip_until.pop(layer_name, None)
    if layer_name in _model_rotation_skip_until:
        _model_rotation_skip_until.pop(layer_name, None)
    # Track functional activity for Tier 1 stability
    _layer_successes[layer_name] = _layer_successes.get(layer_name, 0) + 1
    _layer_last_success[layer_name] = time.time()

# ── Model rotation cooldown for Tier 1 failover ──
# When a Tier 1 model fails and we fall back to a Tier 2+ model,
# the failed Tier 1 model is locked out for LLM_MODEL_ROTATION_COOLDOWN_SECONDS
# (default 480s = 8 minutes) to prevent tier flapping.
# This is independent of the circuit breaker and only triggers on Tier 1 -> Tier 2+ failover.
_model_rotation_skip_until: dict[str, float] = {}

# Minimum successful evaluations required before a Tier 1 model can be re-promoted
TIER_1_RESTORATION_THRESHOLD = 3

# Track which Tier 1 models have been demoted and their restoration progress
_tier1_demoted: dict[str, int] = {}  # layer_name -> successful evals since demotion


def _is_model_in_rotation_cooldown(layer_name: str) -> bool:
    """Return True if the layer is locked out by a Tier 1 failover rotation."""
    if layer_name not in _VALID_LAYER_NAMES:
        return False
    skip_until = _model_rotation_skip_until.get(layer_name, 0.0)
    if skip_until <= 0:
        return False
    if time.time() >= skip_until:
        _model_rotation_skip_until.pop(layer_name, None)
        return False
    return True


def _record_model_rotation_failover(layer_name: str) -> None:
    """Lock out a Tier 1 model for the rotation cooldown after a failover to Tier 2+.

    Called when a Tier 1 layer fails and the system falls back to a lower-priority
    tier. The failed Tier 1 model stays out for LLM_MODEL_ROTATION_COOLDOWN_SECONDS
    (default 480s) so the consensus doesn't flap between tiers on every
    transient failure. Only Tier 1 models trigger this.
    """
    if layer_name not in _VALID_LAYER_NAMES:
        return
    if layer_name not in TIER_1_MODELS:
        # Only Tier 1 models trigger rotation cooldown
        return
    cooldown = float(getattr(config, "LLM_MODEL_ROTATION_COOLDOWN_SECONDS", 480.0))
    _model_rotation_skip_until[layer_name] = time.time() + cooldown
    _tier1_demoted[layer_name] = 0  # Reset restoration counter
    log.warning(
        "LLM Tier 1 model rotation failover: %s locked out for %.0fs (Tier 1 -> Tier 2+ failover)",
        layer_name, cooldown,
    )


def _record_tier1_successful_eval(layer_name: str) -> None:
    """Track successful evaluations for demoted Tier 1 models.

    When a demoted Tier 1 model gets enough successful evaluations
    (TIER_1_RESTORATION_THRESHOLD), it becomes eligible for re-promotion
    after the cooldown expires.
    """
    if layer_name not in TIER_1_MODELS:
        return
    if layer_name in _tier1_demoted:
        _tier1_demoted[layer_name] = _tier1_demoted.get(layer_name, 0) + 1
        if _tier1_demoted[layer_name] >= TIER_1_RESTORATION_THRESHOLD:
            # Model has proven stability; cooldown will expire naturally
            log.info(
                "Tier 1 model %s has %d successful evaluations since demotion, "
                "eligible for re-promotion after cooldown expires",
                layer_name, _tier1_demoted[layer_name]
            )


def _is_tier1_model_eligible_for_restoration(layer_name: str) -> bool:
    """Check if a demoted Tier 1 model has proven stability for re-promotion."""
    if layer_name not in TIER_1_MODELS:
        return False
    if layer_name not in _tier1_demoted:
        return False  # Not demoted
    return _tier1_demoted[layer_name] >= TIER_1_RESTORATION_THRESHOLD


def _build_messages(system_prompt: str, user_prompt: str) -> list:
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n?", re.MULTILINE)

def _strip_fences(text: str) -> str:
    """Remove markdown code fences (```json ... ``` or ``` ... ```)."""
    if not text or not isinstance(text, str):
        return ""
    lines = text.splitlines()
    if not lines:
        return text
    # Strip opening fence on first line
    if _FENCE_RE.match(lines[0]):
        lines = lines[1:]
    # Strip closing fence on last line
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines)

def _extract_json_object(text: str) -> str:
    """Find the first '{' and last '}' and return the substring between them."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return ""
    return text[start:end + 1]

def _parse_llm_response(content: str) -> Optional[Dict[str, Any]]:
    """Parse LLM response text into evaluation dict.

    Strategy:
      1. Strip markdown code fences.
      2. Try json.loads on the whole cleaned content.
      3. Fall back to brace-finding only if step 2 fails.
    """
    if not content or not isinstance(content, str):
        return None
    try:
        cleaned = _strip_fences(content)

        # 1. Try parsing the entire cleaned content as JSON.
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            # 2. Fall back to extracting the first { … last } block.
            snippet = _extract_json_object(cleaned)
            if not snippet:
                return None
            data = json.loads(snippet)

        prob = float(data.get("probability_of_net_profit", 0.0))
        conf = float(data.get("confidence_hold_to_expiry", 0.0))
        reasoning = data.get("reasoning", data.get("reason", ""))

        # S12 fix: require only the documented keys; ignore extra keys with a warning
        required_keys = {"probability_of_net_profit", "confidence_hold_to_expiry"}
        missing_keys = required_keys - set(data.keys())
        if missing_keys:
            raise ValueError(
                f"LLM response missing required keys: {', '.join(sorted(missing_keys))}"
            )
        extra_keys = set(data.keys()) - required_keys - {"reasoning", "reason"}
        if extra_keys:
            log.warning("LLM response contained extra keys (ignored): %s",
                        ', '.join(sorted(extra_keys)))

        return {
            "probability_of_net_profit": max(0.0, min(1.0, prob)),
            "confidence_hold_to_expiry": max(0.0, min(1.0, conf)),
            "reasoning": reasoning,
        }
    except (json.JSONDecodeError, ValueError, TypeError) as e:
        log.debug("LLM response parse failed: %s — content: %s", e, content[:200])
        return None

def _call_layer(layer: dict, messages: list, deadline: float | None = None) -> Optional[Dict[str, Any]]:
    """Call a single LLM layer. Returns parsed result or None."""
    api_key = None
    if layer.get("auth_type") == "vertex_adc":
        api_key = _resolve_vertex_token()
        if not api_key:
            log.debug("Layer %s skipped: no Vertex AI ADC token", layer["name"])
            return None
    elif layer["env_key"]:
        api_key = _resolve_api_key(layer["env_key"])
        if not api_key:
            log.debug("Layer %s skipped: no API key", layer["name"])
            return None

    base_url = layer["base_url"].rstrip("/")
    chat_url = base_url + layer["chat_path"]

    headers = {"Content-Type": "application/json"}
    if layer["auth_header"] and api_key:
        headers[layer["auth_header"]] = layer["auth_prefix"] + api_key

    # Try primary model, then free models
    models_to_try = [layer["model"]] + layer.get("free_models", [])
    max_tokens = layer.get("max_tokens", 256)
    extra_payload = layer.get("extra_payload", {})
    answered_unparseable = False

    for model in models_to_try:
        # Check deadline before each model attempt
        if deadline and time.time() >= deadline:
            log.debug("Layer %s deadline reached, skipping model %s", layer["name"], model)
            return None

        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": max_tokens,
            **extra_payload,
        }

        for attempt in range(MAX_RETRIES_PER_LAYER):
            # Check deadline before each retry attempt
            if deadline and time.time() >= deadline:
                log.debug("Layer %s deadline reached during retries", layer["name"])
                return None
            # Use remaining deadline as request timeout to prevent a single slow
            # request from blowing the overall deadline
            req_timeout = REQUEST_TIMEOUT
            if deadline:
                remaining = deadline - time.time()
                if remaining < req_timeout:
                    req_timeout = max(1, int(remaining))
            try:
                resp = requests.post(
                    chat_url, headers=headers, json=payload,
                    timeout=req_timeout,
                )
                if resp.status_code == 429:
                    wait = float(resp.headers.get("Retry-After", "1"))
                    log.debug("Layer %s rate limited, waiting %.1fs", layer["name"], wait)
                    time.sleep(min(wait, 5))
                    continue
                if resp.status_code != 200:
                    log.debug("Layer %s model %s: HTTP %s",
                              layer["name"], model, resp.status_code)
                    break  # Try next model
                data = resp.json()
                choices = data.get("choices", [])
                if not choices:
                    continue
                msg = choices[0].get("message", {})
                content = (
                    msg.get("content")
                    or msg.get("reasoning_content")
                    or msg.get("reasoning")
                    or ""
                )
                result = _parse_llm_response(content)
                if result:
                    result["layer"] = layer["name"]
                    result["model"] = model
                    return result
                # HTTP 200 with unparseable content: the endpoint is alive but
                # this call is a FAILURE, so stop burning the layer budget on
                # retries of the same model and move to the next one.
                answered_unparseable = True
                _layer_unparseable[layer["name"]] = (
                    _layer_unparseable.get(layer["name"], 0) + 1)
                log.debug("Layer %s model %s: HTTP 200 with unparseable "
                          "content (failure %d)", layer["name"], model,
                          _layer_unparseable[layer["name"]])
                break
            except requests.RequestException as e:
                log.debug("Layer %s model %s attempt %d failed: %s",
                          layer["name"], model, attempt + 1, e)
                time.sleep(BACKOFF_BASE * (attempt + 1))
                continue

    if answered_unparseable:
        log.warning("Layer %s answered HTTP 200 but no model produced "
                    "parseable JSON - counted as a layer failure",
                    layer["name"])
    return None

# T13-25: per-market verdict cache — evaluate once per (ticker, side, entry
# price) per LLM_VERDICT_TTL_SECONDS; the hot path reads the cache so its
# p99 cost is a dict lookup (< 1 ms). Only successful verdicts are cached.
_VERDICT_TTL_S = float(getattr(config, "LLM_VERDICT_TTL_SECONDS", 300.0))
_verdict_cache: Dict[tuple, tuple] = {}
_verdict_lock = threading.Lock()


def _verdict_key(signal_info: dict) -> tuple:
    return (
        str(signal_info.get("ticker", "")),
        str(signal_info.get("side") or signal_info.get("direction", "")).upper(),
        int(signal_info.get("entry_price", 0) or 0),
    )


def evaluate_trade(signal_info: dict) -> Optional[Dict[str, Any]]:
    """
    Evaluate a trade signal using the NVIDIA LLM API.

    Args:
        signal_info: dict with keys like ticker, direction, entry_price,
                     contracts, dollar_risk, mid, skew, trend, minutes_left,
                     source, strength, signal_reason. Absolute balances and
                     inbox-derived checkpoints are deliberately NOT read:
                     nothing private or other-agent content goes out (B9).

    Returns:
        dict with probability_of_net_profit, confidence_hold_to_expiry,
        reasoning, layer, model — or None if the API call fails.
    """
    key = _verdict_key(signal_info)
    now = time.time()
    with _verdict_lock:
        hit = _verdict_cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
    result = _evaluate_trade_uncached(signal_info)
    if result is not None:
        with _verdict_lock:
            _verdict_cache[key] = (now + _VERDICT_TTL_S, result)
            if len(_verdict_cache) > 4096:  # bound memory: drop oldest
                oldest = min(_verdict_cache, key=lambda k: _verdict_cache[k][0])
                _verdict_cache.pop(oldest, None)
    return result


def _evaluate_trade_uncached(signal_info: dict) -> Optional[Dict[str, Any]]:
    system_prompt = (
        "You are a disciplined Kalshi 15-minute binary crypto market trading analyst. "
        "The strategy being evaluated is a GATED FAVOURITE: take liquidity on the favourite side "
        "(YES or NO at 75-99c) to hold to settlement when cross-venue spot price, strike, and momentum "
        "confirm positive EV after fees. "
        "Evaluate whether the candidate trade's spot position relative to strike is strong and genuine. "
        "Return ONLY valid JSON with exactly these keys: "
        "\"probability_of_net_profit\" (number 0-1) and "
        "\"confidence_hold_to_expiry\" (number 0-1). "
        "Optionally include \"reasoning\" (string). No other keys, no extra text."
    )

    user_prompt = json.dumps({
        "ticker": signal_info.get("ticker", ""),
        "target_side": (signal_info.get("side") or signal_info.get("direction", "")).upper(),
        "entry_price_cents": signal_info.get("entry_price", 0),
        "target_side_mid_cents": signal_info.get("mid_side", signal_info.get("mid", 50)),
        "spot_price": signal_info.get("spot_price"),
        "strike_price": signal_info.get("strike_price"),
        "spot_vs_strike_diff": signal_info.get("spot_diff"),
        "minutes_left": signal_info.get("minutes_left", 0),
        "signal_reason": _sanitize_text(signal_info.get("signal_reason", "")),
        "contracts": signal_info.get("contracts", 0),
        "dollar_risk": signal_info.get("dollar_risk", 0.0),
        "skew_cents": signal_info.get("skew", 0),
    })

    messages = _build_messages(system_prompt, user_prompt)

    last_error = None
    deadline = time.time() + config.LLM_EVAL_DEADLINE_SECONDS
    layer_idx = 0
    evals = []
    quorum = getattr(config, "LLM_CONSENSUS_QUORUM", 2)
    # Per-layer hard budget (LLM_LAYER_BUDGET_SECONDS): a single dead or slow
    # layer can no longer consume the whole deadline, and a layer that fails,
    # times out, or answers HTTP 200 with unparseable content is a FAILURE -
    # the consensus proceeds on the survivors rather than blocking.
    layer_budget = float(getattr(config, "LLM_LAYER_BUDGET_SECONDS", 5.0))

    for layer in _ordered_layers():
        # Stop evaluating layers once we're close to the deadline so a slow
        # LLM can't blow the cycle timeout.
        if time.time() >= deadline:
            log.warning(
                "LLM evaluation deadline (%.0fs) reached — stopping after %d completed layers",
                config.LLM_EVAL_DEADLINE_SECONDS, layer_idx,
            )
            break
        layer_name = layer["name"]
        if evals and LAYER_MEASURED_SECONDS.get(layer_name, 0.0) > layer_budget:  # reviewed: a layer measured slower than its own budget cannot answer in time; skip it once survivors already carry a verdict
            log.debug("Layer %s skipped: measured %.1fs exceeds budget %.1fs with %d eval(s)",
                      layer_name, LAYER_MEASURED_SECONDS[layer_name], layer_budget, len(evals))
            continue
        layer_idx += 1
        if _is_circuit_open(layer_name):
            log.debug("Layer %s skipped: circuit breaker open", layer_name)
            continue
        try:
            layer_deadline = time.time() + min(
                layer_budget, max(1.0, deadline - time.time()))
            started = time.time()
            result = _call_layer(layer, messages, layer_deadline)
            if result:
                _record_layer_success(layer_name)
                evals.append(result)
                log.info(
                    "LLM eval [%s/%s]: prob=%.2f conf=%.2f (%.2fs)",
                    result["layer"], result.get("model", "?"),
                    result["probability_of_net_profit"],
                    result["confidence_hold_to_expiry"], time.time() - started,
                )
                if len(evals) >= quorum:
                    break
            else:
                _record_layer_failure(layer_name)
                if layer_idx == 1:
                    _record_model_rotation_failover(layer_name)
                last_error = f"{layer_name}: returned None (no result)"
                log.info("LLM layer %s FAILED after %.2fs (budget %.1fs) - "
                         "consensus proceeds on the survivors",
                         layer_name, time.time() - started, layer_budget)
        except Exception as e:
            last_error = e
            _record_layer_failure(layer_name)
            if layer_idx == 1:
                _record_model_rotation_failover(layer_name)
            log.debug("Layer %s failed: %s", layer_name, e)
            continue

    if evals:
        avg_prob = sum(e["probability_of_net_profit"] for e in evals) / len(evals)
        avg_conf = sum(e["confidence_hold_to_expiry"] for e in evals) / len(evals)
        layers_used = "+".join(e["layer"] for e in evals)
        models_used = "+".join(e.get("model", "?") for e in evals)
        reasonings = [f"[{e['layer']}]: {e.get('reasoning', '')}" for e in evals if e.get("reasoning")]
        log.info(
            "LLM consensus (%d models: %s): avg_prob=%.2f avg_conf=%.2f",
            len(evals), layers_used, avg_prob, avg_conf,
        )
        return {
            "probability_of_net_profit": round(avg_prob, 4),
            "confidence_hold_to_expiry": round(avg_conf, 4),
            "reasoning": " | ".join(reasonings) if reasonings else "",
            "layer": f"consensus({layers_used})" if len(evals) > 1 else evals[0]["layer"],
            "model": models_used if len(evals) > 1 else evals[0].get("model", "?"),
            "evals_count": len(evals),
            # LLM CONSENSUS POWERS (2026-12-04): the consensus's per-layer
            # values travel with the verdict so the calibration ledger can
            # pair each layer's confidence with the realized outcome.
            "layers": [
                {"layer": e["layer"], "model": e.get("model", "?"),
                 "prob": round(float(e["probability_of_net_profit"]), 4),
                 "conf": round(float(e["confidence_hold_to_expiry"]), 4)}
                for e in evals
            ],
        }

    log.warning("LLM eval failed across all layers — last error: %s", last_error)
    return None

def should_block_trade(signal_info: dict, min_probability: float = 0.65, min_confidence: float = 0.45,
                       repo_win_prob: float | None = None) -> tuple:
    """
    Determine if a trade should be blocked based on LLM evaluation.

    Returns (should_block: bool, eval_result: dict or None).
    Blocks if probability < min_probability OR confidence < min_confidence.

    repo_win_prob: the caller's own model win probability for this candidate's
    SIDE (TradeSignal.win_prob, set by signals.py from
    model.model_probability_from_market, side-flipped). When supplied and
    LLM_VETO_USE_REPO_Q is on it REPLACES the free-text
    `probability_of_net_profit` in the probability test only
    (hb-llmcalib-20261207).

    WHAT IS MEASURED AND WHAT IS NOT (R4, review hb-vetorev-20261207): the
    quantity actually substituted here is TradeSignal.win_prob, and NO TAPE
    carries it beside an LLM verdict and a settled outcome, so its
    calibration magnitude is UNQUANTIFIED. The 854-row measurement quoted in
    the config flag measured the GATES-LOG "q" (ATR-sigma normal_cdf plus the
    measured YES-side floor and the momentum boost), which is a SIBLING of
    win_prob - same semantics, different volatility source and post
    processing - NOT gates.py's net_ev input in the sense the earlier comment
    claimed: gates.py prices net_ev against its own q, and signals.py sizes
    Kelly against win_prob, so they are two parallel model numbers. The
    direction is supported (both are the repo's model probability of the
    candidate side winning and the free-text one measured low); the magnitude
    of the win_prob substitution is NOT. Reversal condition and measurement
    plan: R1's prob_tested is booked on every row this decides, so the
    win_prob-vs-realized calibration can be computed from booked rows; until
    n>=30 such rows exist the honest verdict is "supported in direction,
    unquantified in magnitude".

    This is a substitution of the input quantity, never a threshold change:
    when repo_win_prob is None or the flag is off the behaviour is unchanged.
    The confidence test, fail-open/fail-safe, quorum, deadline and the
    advisory/override paths are untouched, and the free-text value still
    travels in eval_result so the calibration ledger keeps pairing it with
    realized outcomes.
    """
    result = None
    global _FAIL_OPEN_STREAK
    try:
        result = evaluate_trade(signal_info)
    except Exception as e:  # unexpected eval crash/timeout -> fail open, never stall
        log.exception("LLM eval raised - fail-open, allowing trade: %r", e)
        _FAIL_OPEN_STREAK += 1
        streak_limit = int(getattr(config, "LLM_FAIL_OPEN_ALERT_STREAK", 3) or 0)
        if streak_limit and _FAIL_OPEN_STREAK >= streak_limit:
            _fail_open_alert(_FAIL_OPEN_STREAK)
        if config.LLM_EVAL_FAIL_OPEN:
            return False, None
        return True, None
    if not result:
        if config.LLM_EVAL_FAIL_OPEN:
            # B9: consecutive fail-opens mean the model is effectively absent;
            # after LLM_FAIL_OPEN_ALERT_STREAK in a row, fire the alert hook.
            _FAIL_OPEN_STREAK += 1
            streak_limit = int(getattr(config, "LLM_FAIL_OPEN_ALERT_STREAK", 3) or 0)
            if streak_limit and _FAIL_OPEN_STREAK >= streak_limit:
                _fail_open_alert(_FAIL_OPEN_STREAK)
            log.warning("NVIDIA LLM eval failed — fail-open, allowing trade")
            return False, None
        return True, None  # Can't evaluate — block by default (fail-safe)

    _FAIL_OPEN_STREAK = 0  # a successful eval clears the streak
    prob = result["probability_of_net_profit"]
    conf = result.get("confidence_hold_to_expiry", 0.0)
    # hb-llmcalib-20261207: substitute the measured quantity for the free-text
    # one in the probability test ONLY. Absent repo evidence (repo_win_prob is
    # None), a non-finite value, or the flag off -> the free-text value is used
    # exactly as before. R2 (review hb-vetorev-20261207): float("nan") succeeds
    # and "nan < min_probability" is False, which would silently disable the
    # probability test, so a non-finite repo q is refused loudly instead.
    repo_q = None
    if repo_win_prob is not None and getattr(config, "LLM_VETO_USE_REPO_Q", False):  # reviewed: None repo evidence must fall back to the free-text value, never to a fabricated probability
        try:
            repo_q = float(repo_win_prob)
        except (TypeError, ValueError):
            repo_q = None
        if repo_q is not None and not math.isfinite(repo_q):  # reviewed: a non-finite repo q would make the probability test a silent no-op (nan < thr is False) - refuse and fall back, loudly
            log.error(
                "LLM VETO repo q non-finite for %s (repo_win_prob=%r) - "
                "falling back to the free-text probability, NOT to a pass",
                signal_info.get("ticker", "?"), repo_win_prob)
            repo_q = None
    prob_tested = repo_q if repo_q is not None else prob
    result["repo_win_prob"] = repo_q
    result["prob_tested"] = prob_tested

    # Use the caller's thresholds. Reading config here made the arguments
    # no-ops, so a caller that tightened them silently changed nothing.
    should_block = prob_tested < min_probability or conf < min_confidence
    if should_block:
        log.info(
            "LLM BLOCK %s - prob=%.2f%s conf=%.2f (min_prob=%.2f min_conf=%.2f)",
            signal_info.get("ticker", "?"), prob_tested,
            "" if repo_q is None else " (repo q)", conf,
            min_probability, min_confidence
        )
    return should_block, result