"""Isolated research-only long-term trend analysis package."""
from .engine import TrendConfig, TrendResult, analyze, walk_forward
from .paper_trials import simulate_paper_trials, summarize_trials

__all__ = ["TrendConfig", "TrendResult", "analyze", "walk_forward", "simulate_paper_trials", "summarize_trials"]
