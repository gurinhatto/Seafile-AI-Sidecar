"""The curator: slow, optional work for a local vision language model (Qwen-VL).

Runs as its own container (`python -m memories curator`), so a slow model never
holds up crawling, indexing or the API. See service.py.
"""
