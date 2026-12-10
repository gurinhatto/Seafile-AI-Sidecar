"""Automatic tags from CLIP embeddings and text prompts (no extra model)."""

from __future__ import annotations

import numpy as np

# label -> prompts. The first entries feed filters used by stories.
PROMPTS: dict[str, list[str]] = {
    "screenshot": ["a screenshot of a phone screen", "a screenshot of a computer screen"],
    "document": ["a photo of a document", "a scanned page of text"],
    "receipt": ["a photo of a receipt", "an invoice"],
    "whiteboard": ["a photo of a whiteboard"],
    "meme": ["a meme with text"],
    "food": ["a photo of food", "a plate of food"],
    "pets": ["a photo of a dog", "a photo of a cat"],
    "beach": ["a photo of a beach", "the sea and sand"],
    "mountain": ["a photo of mountains"],
    "city": ["a photo of a city street", "buildings in a city"],
    "nature": ["a photo of a forest", "a landscape with trees"],
    "sunset": ["a photo of a sunset"],
    "party": ["a photo of a party", "people dancing at a party"],
    "birthday": ["a birthday cake with candles", "a birthday celebration"],
    "family": ["a family photo", "parents with their children"],
    "friends": ["a group of friends together"],
    "selfie": ["a selfie"],
    "group": ["a group photo of people"],
    "baby": ["a photo of a baby"],
    "car": ["a photo of a car"],
    "night": ["a photo taken at night"],
    "snow": ["a photo of snow"],
    "sport": ["people playing sport"],
}

HIDE_FROM_STORIES = {"screenshot", "document", "receipt", "whiteboard", "meme"}
AESTHETIC_GOOD = ["a beautiful photo", "a professional photograph"]
AESTHETIC_BAD = ["a blurry photo", "a bad photo"]

TOP_K = 3
MIN_PROB = 0.15
LOGIT_SCALE = 100.0


class TagModel:
    def __init__(self, clip) -> None:
        self.labels = list(PROMPTS)
        vecs = []
        for label in self.labels:
            e = clip.encode_text(PROMPTS[label]).mean(axis=0)
            vecs.append(e / np.linalg.norm(e))
        self.label_vecs = np.stack(vecs)
        good = clip.encode_text(AESTHETIC_GOOD).mean(axis=0)
        bad = clip.encode_text(AESTHETIC_BAD).mean(axis=0)
        self.good = good / np.linalg.norm(good)
        self.bad = bad / np.linalg.norm(bad)

    def tags(self, emb: np.ndarray) -> list[tuple[str, float]]:
        logits = LOGIT_SCALE * (self.label_vecs @ emb)
        p = np.exp(logits - logits.max())
        p /= p.sum()
        order = np.argsort(-p)[:TOP_K]
        return [(self.labels[i], float(p[i])) for i in order if p[i] >= MIN_PROB]

    def aesthetic(self, emb: np.ndarray) -> float:
        return float(self.good @ emb - self.bad @ emb)
