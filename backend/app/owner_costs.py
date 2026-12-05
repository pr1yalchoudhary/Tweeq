"""Owner-only list-rate estimates, reviewed 2026-12-05. Never reads public floors.

USD rates: https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits
125% of list price, rounded UP to an integer microUSD. No promotional discounts.
Legacy free model is conservatively priced as its paid counterpart, never at zero.
Voice CRUD has no published standalone price: retain an explicit policy allowance.
These are estimates, NOT provider-reported charges.
"""
import math
from fastapi import HTTPException

TTS_RATES = {'s2.1-pro-free': 15, 's2.1-pro': 15, 's2-pro': 15, 'drama-3': 50}
PRICING_VERSION = '2026-12-05-list-125pct'


def estimate(kind, *, text='', seconds=0, model='', **_):
    if kind == 'tts':
        if model not in TTS_RATES:
            raise HTTPException(503, 'Owner cost estimate unavailable for this model.')
        return max(1, math.ceil(len(text.encode('utf-8')) * TTS_RATES[model] * 1.25))
    if kind == 'asr':
        if model not in ('', 'transcribe-1-pro') or not math.isfinite(seconds) or seconds <= 0:
            raise HTTPException(422, 'Invalid owner transcription model or duration.')
        return math.ceil(math.ceil(seconds) * 100 * 1.25)
    if kind == 'voice_create':
        return 200000  # Unverified voice preparation policy reserve, retained after success.
    if kind == 'voice_status':
        return 1000  # Unverified metadata policy reserve; bounded polling, never assumed free.
    raise HTTPException(503, 'Owner cost estimate unavailable for this operation.')
