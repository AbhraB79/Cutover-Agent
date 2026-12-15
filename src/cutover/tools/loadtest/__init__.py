"""Load-test harness (v0.31): `python -m cutover.tools.loadtest <scenario> ...`.

Measures the agent at plan sizes and reply bursts far beyond the sample plan, with the mock mail and
chat adapters and a fake classifier only (no network, no real provider). It changes nothing in the
product: it calls the same functions the agent loop and the UI buttons call, on a throwaway SQLite file.
See docs/LOADTEST.md for the scenarios, the targets and the recorded baselines.
"""
