"""Shared action vocabulary and the wire contract; no model dependencies."""
import math

MODEL = "InternVideo2-Stage2-1B-224p-f4"
SCORE_NOTE = "Cosine similarities rank the supplied prompts; they are not calibrated probabilities."
PROMPTS = {
    "using_phone": ["A worker is looking at a mobile phone.", "A kitchen worker is using a mobile phone."],
    "cleaning_table": ["A worker is wiping a table with a cloth.", "A worker is cleaning a counter or work surface."],
    "mopping": ["A worker is mopping the floor with a mop.", "A person is cleaning the floor using a mop."],
    "cleaning_floor": ["A worker is cleaning the kitchen floor.", "A worker is sweeping the floor with a broom."],
    "other": ["A worker is preparing food at a counter.", "A worker is walking through the kitchen.",
              "A worker is standing still.", "A worker is carrying an object.", "A worker is washing dishes at a sink."],
}


def integer(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def number(value, name, lo, hi):
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        v = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{name} must be a number") from None
    if not math.isfinite(v) or not lo <= v <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return v


def prompts(value=None):
    value = PROMPTS if value is None else value
    if not isinstance(value, dict) or not 2 <= len(value) <= 32:
        raise ValueError("provide 2–32 action labels and their English prompts, including 'other'")
    if "other" not in value:
        raise ValueError("include an 'other' label so the model can abstain")
    out = {}
    for label, phrases in value.items():
        if not isinstance(label, str) or not label or len(label) > 80 or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in label):
            raise ValueError("labels must use lowercase letters, numbers and underscores (max 80)")
        if isinstance(phrases, str):
            phrases = [phrases]
        if not isinstance(phrases, list) or not 1 <= len(phrases) <= 8 or any(
                not isinstance(p, str) or not p.strip() or len(p) > 500 for p in phrases):
            raise ValueError(f"{label}: provide 1–8 nonempty prompts (max 500 characters each)")
        out[label] = [p.strip() for p in phrases]
    return out


def prediction(value, vocabulary):
    if not isinstance(value, dict) or value.get("model") != MODEL:
        raise ValueError("endpoint did not return the expected InternVideo2 model")
    scores = value.get("scores")
    if not isinstance(scores, dict) or set(scores) != set(vocabulary):
        raise ValueError("endpoint scores do not match the requested action labels")
    scores = {k: number(v, f"score for {k}", -1.001, 1.001) for k, v in scores.items()}
    ranking = sorted(scores, key=scores.get, reverse=True)
    return {"model": MODEL, "scores": scores, "ranking": ranking, "score_note": SCORE_NOTE}
