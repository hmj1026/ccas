"""關鍵字分類引擎。

根據正規化後的商家名稱與 RuleSet 中的關鍵字進行比對，
採用最長關鍵字優先、同長度以較小 id 決定的 deterministic 規則。
無命中時回傳固定分類值 ``未分類``。
"""

from ccas.classifier.rules import ClassificationRule, RuleSet, normalize
from ccas.constants import DEFAULT_CATEGORY  # re-export for backward compat

__all__ = ["DEFAULT_CATEGORY", "classify", "normalize"]


def classify(merchant: str, rule_set: RuleSet) -> str:
    """根據 RuleSet 為商家名稱進行分類。

    比對規則：
    - 關鍵字於載入規則時預先正規化，商家名稱於比對時正規化一次再做子字串比對
    - 多個關鍵字命中時，取最長關鍵字
    - 長度相同時，取 rule_id 較小者
    - 無命中回傳 ``未分類``

    Args:
        merchant: 原始商家名稱。
        rule_set: 分類規則集合。

    Returns:
        匹配的分類名稱，或 ``未分類``。
    """
    normalized_merchant = normalize(merchant)

    best: ClassificationRule | None = None
    best_len = 0

    for rule in rule_set.rules:
        normalized_keyword = rule.normalized_keyword
        if normalized_keyword not in normalized_merchant:
            continue
        curr_len = len(normalized_keyword)
        if best is None:
            best = rule
            best_len = curr_len
            continue
        # 最長關鍵字優先；同長度取較小 id
        if curr_len > best_len:
            best = rule
            best_len = curr_len
        elif curr_len == best_len and rule.rule_id < best.rule_id:
            best = rule

    if best is None:
        return DEFAULT_CATEGORY
    return best.category
