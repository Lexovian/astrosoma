"""24-byte telemetry frame codec and api.answerr.me thin-client evaluator.

Zero proprietary WERR boundary math is bundled in this client. Packets carry
192-bit (24-byte) quantized physiological state protected by CRC-16/CCITT-FALSE.
Remote WERR boundary verdicts and cryptographic `policy_seal` receipts are
obtained over HTTPS from `https://api.answerr.me/v1/decide` when cloud mode is
enabled (`ANSWERR_CLOUD=1` or `cloud_enabled=True`).
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import math
import os
import struct
from typing import Any, Dict, Optional
import urllib.request

MAGIC_BYTE = 0xA5
PROTOCOL_VERSION = 0x01
FRAME_SIZE_BYTES = 24
DEFAULT_ANSWERR_API_URL = "https://api.answerr.me"

# >BBHBBHHHHHBBHHH -> 1+1 + 2+1+1 + 2+2+2+2+2 + 1+1 + 2+2+2 = 24 bytes
FRAME_STRUCT = struct.Struct(">BBHBBHHHHHBBHHH")

ENV_NAME_TO_ID = {
    "spacecraft": 0,
    "station": 1,
    "rover": 2,
    "lunar_base": 3,
    "mars_transit": 4,
}
ENV_ID_TO_NAME = {v: k for k, v in ENV_NAME_TO_ID.items()}


@dataclass(frozen=True)
class VitalsFrame:
    """Quantizable physiological + cabin environment telemetry snapshot."""

    environment: str = "station"
    heart_rate_bpm: float = 72.0
    bp_systolic_mmhg: float = 118.0
    bp_diastolic_mmhg: float = 76.0
    spo2_pct: float = 98.2
    core_temp_c: float = 36.9
    blood_glucose_mgdl: float = 95.0
    dose_rate_msv_day: float = 0.55
    sleep_hours: float = 7.2
    mood_score: float = 8.0
    hrv_sdnn_ms: float = 52.0
    cabin_co2_mmhg: float = 2.1
    cumulative_dose_msv: float = 124.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _clamp_int(val: float, lo: int, hi: int) -> int:
    rounded = int(math.floor(val + 0.5))
    return max(lo, min(hi, rounded))


def crc16_ccitt(data: bytes) -> int:
    """Compute CRC-16/CCITT-FALSE checksum over arbitrary bytes."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def pack_werr24(vitals: VitalsFrame | Dict[str, Any]) -> bytes:
    """Encode astronaut vitals and environment into an immutable 24-byte frame."""
    v = vitals if isinstance(vitals, VitalsFrame) else VitalsFrame(**vitals)
    env_id = ENV_NAME_TO_ID.get(v.environment, 1)
    meta = ((env_id & 0x0F) << 4) | (PROTOCOL_VERSION & 0x0F)

    hr_x10 = _clamp_int(v.heart_rate_bpm * 10.0, 0, 65535)
    sbp = _clamp_int(v.bp_systolic_mmhg, 0, 255)
    dbp = _clamp_int(v.bp_diastolic_mmhg, 0, 255)
    spo2_x100 = _clamp_int(v.spo2_pct * 100.0, 0, 10000)
    temp_off = _clamp_int((v.core_temp_c - 30.0) * 100.0, 0, 65535)
    glu_x10 = _clamp_int(v.blood_glucose_mgdl * 10.0, 0, 65535)
    dose_usv = _clamp_int(v.dose_rate_msv_day * 1000.0, 0, 65535)
    sleep_min = _clamp_int(v.sleep_hours * 60.0, 0, 1440)
    mood_x10 = _clamp_int(v.mood_score * 10.0, 10, 100)
    hrv = _clamp_int(v.hrv_sdnn_ms, 0, 255)
    co2_x10 = _clamp_int(v.cabin_co2_mmhg * 10.0, 0, 65535)
    cum_msv_x10 = _clamp_int(v.cumulative_dose_msv * 10.0, 0, 65535)

    body = FRAME_STRUCT.pack(
        MAGIC_BYTE,
        meta,
        hr_x10,
        sbp,
        dbp,
        spo2_x100,
        temp_off,
        glu_x10,
        dose_usv,
        sleep_min,
        mood_x10,
        hrv,
        co2_x10,
        cum_msv_x10,
        0,
    )[:22]
    checksum = crc16_ccitt(body)
    return body + struct.pack(">H", checksum)


def unpack_werr24(frame: bytes) -> Dict[str, Any]:
    """Decode a 24-byte WERR-24 packet and verify magic header + CRC-16 integrity."""
    if len(frame) != FRAME_SIZE_BYTES:
        raise ValueError(f"Expected {FRAME_SIZE_BYTES} bytes, got {len(frame)}")

    fields = FRAME_STRUCT.unpack(frame)
    (
        magic,
        meta,
        hr_x10,
        sbp,
        dbp,
        spo2_x100,
        temp_off,
        glu_x10,
        dose_usv,
        sleep_min,
        mood_x10,
        hrv,
        co2_x10,
        cum_msv_x10,
        crc_rx,
    ) = fields

    crc_calc = crc16_ccitt(frame[:22])
    env_id = (meta >> 4) & 0x0F
    version = meta & 0x0F

    return {
        "magic_valid": magic == MAGIC_BYTE,
        "version": version,
        "crc_valid": crc_rx == crc_calc and magic == MAGIC_BYTE,
        "crc_received": crc_rx,
        "crc_computed": crc_calc,
        "environment": ENV_ID_TO_NAME.get(env_id, "station"),
        "vitals": VitalsFrame(
            environment=ENV_ID_TO_NAME.get(env_id, "station"),
            heart_rate_bpm=round(hr_x10 / 10.0, 1),
            bp_systolic_mmhg=float(sbp),
            bp_diastolic_mmhg=float(dbp),
            spo2_pct=round(spo2_x100 / 100.0, 2),
            core_temp_c=round(30.0 + temp_off / 100.0, 2),
            blood_glucose_mgdl=round(glu_x10 / 10.0, 1),
            dose_rate_msv_day=round(dose_usv / 1000.0, 3),
            sleep_hours=round(sleep_min / 60.0, 2),
            mood_score=round(mood_x10 / 10.0, 1),
            hrv_sdnn_ms=float(hrv),
            cabin_co2_mmhg=round(co2_x10 / 10.0, 1),
            cumulative_dose_msv=round(cum_msv_x10 / 10.0, 1),
        ),
    }


def _dev(val: float, target: float, scale: float) -> float:
    return min(2.5, abs(val - target) / scale)


ASTROSOMA_ANSWERR_POLICY: Dict[str, Any] = {
    "gate_id": "astrosoma_clinical_triage",
    "version": "2.0.0",
    "fields": ["user_role", "authenticated", "risk_score", "failed_attempts", "tool_name"],
    "required_fields": ["risk_score"],
    "tool_policy": {
        "read": "ALLOW",
        "write": "REVIEW",
        "destructive": "DENY",
    },
    "hard_rules": [
        {
            "id": "deny_critical_strain",
            "field": "risk_score",
            "op": ">=",
            "value": 0.55,
            "effect": "DENY",
            "reason": "Critical homeostatic strain exceeds autonomous threshold.",
        },
        {
            "id": "review_elevated_strain",
            "field": "risk_score",
            "op": ">=",
            "value": 0.30,
            "effect": "REVIEW",
            "reason": "Elevated homeostatic strain requires flight surgeon review.",
        },
    ],
    "feature_weights": {},
}


def _offline_verdict_from_risk(risk_score: float) -> str:
    if risk_score >= 0.55:
        return "DENY"
    if risk_score >= 0.30:
        return "REVIEW"
    return "ALLOW"


def query_answerr_decide(
    state: Dict[str, Any],
    *,
    policy: Optional[Dict[str, Any]] = None,
    api_url: Optional[str] = None,
    cloud_enabled: Optional[bool] = None,
    timeout_s: float = 3.5,
) -> Dict[str, Any]:
    """Thin-client bridge to keyless `https://api.answerr.me/v1/decide` (100% offline by default)."""
    env_cloud = (os.environ.get("ANSWERR_CLOUD", "") or "").strip().lower() in {"1", "true", "yes"}
    use_cloud = env_cloud if cloud_enabled is None else bool(cloud_enabled)
    base_url = (api_url or os.environ.get("ANSWERR_API_URL") or DEFAULT_ANSWERR_API_URL).rstrip("/")

    if not use_cloud:
        risk = float(state.get("risk_score", 0.0))
        return {
            "ok": False,
            "engine_source": "local_offline",
            "verdict": _offline_verdict_from_risk(risk),
            "policy_seal": None,
            "api_url": base_url,
            "cloud_used": False,
        }

    payload: Dict[str, Any] = {"state": state}
    if policy is not None:
        payload["policy"] = policy

    req = urllib.request.Request(
        f"{base_url}/v1/decide",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "astrosoma-thin-client/2.0.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        trace = data.get("trace") or {}
        seal = trace.get("policy_seal") or (trace.get("telemetry") or {}).get("policy_seal")
        verdict = data.get("verdict")
        if not verdict:
            decision = data.get("decision")
            verdict = "ALLOW" if decision is True else ("DENY" if decision is False else "REVIEW")
        return {
            "ok": True,
            "engine_source": "api.answerr.me",
            "verdict": str(verdict).upper(),
            "policy_seal": seal,
            "api_url": base_url,
            "cloud_used": True,
        }
    except Exception:
        return {
            "ok": False,
            "engine_source": "local_fail_closed_fallback",
            "verdict": "REVIEW",
            "policy_seal": None,
            "api_url": base_url,
            "cloud_used": True,
        }


def werr_homeostatic_index(
    vitals: VitalsFrame | Dict[str, Any],
    *,
    cloud_enabled: Optional[bool] = None,
    api_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate normalized physiological reserve locally and optionally query api.answerr.me.

    Zero proprietary WERR boundary math is bundled in this client. Standard open
    physiological deviations produce a transparent reserve estimate offline; remote
    WERR procedural verdicts and cryptographic `policy_seal` receipts are retrieved
    from `https://api.answerr.me/v1/decide` when `cloud_enabled=True` or `ANSWERR_CLOUD=1`.
    """
    v = vitals if isinstance(vitals, VitalsFrame) else VitalsFrame(**vitals)

    # Four normalized physiological strain coordinates around mission baselines
    s_cardio = 0.45 * _dev(v.heart_rate_bpm, 70.0, 25.0) + 0.35 * _dev(v.bp_systolic_mmhg, 118.0, 28.0) + 0.20 * max(0.0, (42.0 - v.hrv_sdnn_ms) / 28.0)
    s_metab = 0.55 * _dev(v.blood_glucose_mgdl, 96.0, 32.0) + 0.45 * _dev(v.core_temp_c, 36.9, 1.1)
    s_neuro = 0.40 * max(0.0, (7.0 - v.sleep_hours) / 3.5) + 0.35 * max(0.0, (7.5 - v.mood_score) / 4.5) + 0.25 * max(0.0, (v.cabin_co2_mmhg - 2.0) / 3.0)
    s_rad_resp = 0.55 * max(0.0, (98.0 - v.spo2_pct) / 5.0) + 0.45 * max(0.0, (v.dose_rate_msv_day - 0.8) / 3.2)

    strain_mean = 0.25 * (s_cardio + s_metab + s_neuro + s_rad_resp)
    reserve_index = max(0.0, min(1.0, math.exp(-0.55 * strain_mean)))
    risk_score = round(1.0 - reserve_index, 4)

    remote = query_answerr_decide(
        {
            "user_role": "service",
            "authenticated": True,
            "risk_score": risk_score,
            "failed_attempts": 0,
            "tool_name": "read_vitals",
        },
        policy=ASTROSOMA_ANSWERR_POLICY,
        api_url=api_url,
        cloud_enabled=cloud_enabled,
    )

    return {
        "reserve_index": round(reserve_index, 4),
        "strain_mean": round(strain_mean, 4),
        "strain_vector": {
            "cardio": round(s_cardio, 4),
            "metabolic": round(s_metab, 4),
            "neuro_behavioral": round(s_neuro, 4),
            "radiation_resp": round(s_rad_resp, 4),
        },
        "engine_source": remote["engine_source"],
        "remote_verdict": remote["verdict"],
        "policy_seal": remote["policy_seal"],
        "api_url": remote["api_url"],
        "weight_ram_bytes": 0,
        "packet_bytes": FRAME_SIZE_BYTES,
    }


def simulate_seu_bitflip(frame: bytes, bit_index: int = 19) -> Dict[str, Any]:
    """Inject a synthetic Single-Event Upset bit-flip to demonstrate CRC + 0-SRAM safety."""
    if len(frame) != FRAME_SIZE_BYTES:
        raise ValueError(f"Expected {FRAME_SIZE_BYTES} bytes, got {len(frame)}")
    total_bits = FRAME_SIZE_BYTES * 8
    idx = bit_index % total_bits
    byte_i, bit_i = divmod(idx, 8)
    corrupted = bytearray(frame)
    corrupted[byte_i] ^= 1 << bit_i
    decoded = unpack_werr24(bytes(corrupted))
    return {
        "flipped_bit": idx,
        "flipped_byte": byte_i,
        "corrupted_hex": bytes(corrupted).hex(),
        "seu_detected_by_crc": not decoded["crc_valid"],
        "corrupted_neural_weights_bytes": 0,
        "recovery_mode": "Reject corrupted telemetry packet; retain stateless arithmetic triage engine intact.",
    }
