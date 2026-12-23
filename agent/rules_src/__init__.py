"""Rule source package. Each module exposes RULES (list of dicts)."""
from . import pressure_pricing, addons_finance, lease_trade, paper_history_online, psych_ai

ALL_RULES = (
    pressure_pricing.RULES
    + addons_finance.RULES
    + lease_trade.RULES
    + paper_history_online.RULES
    + psych_ai.RULES
)
