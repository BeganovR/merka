from __future__ import annotations

import json
import re
from datetime import date


def _serialized(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def ranked(rows: list[dict], query: str, limit: int) -> list[dict]:
    tokens = set(re.findall(r"[\w%]+", query.casefold()))
    def score(row):
        words = set(re.findall(r"[\w%]+", _serialized(row).casefold()))
        return len(tokens & words)
    return sorted(rows, key=score, reverse=True)[:limit]


def _clip(text: str, budget: int) -> str:
    if len(_serialized(text)) <= budget:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(_serialized(text[:middle])) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _messages(rows: list[dict], budget: int) -> list[dict]:
    if not rows:
        return []
    empty = [{**row, "text": ""} for row in rows]
    allowance = max(0, (budget - len(_serialized(empty)) - len(rows) * 20) // len(rows))
    result = []
    for row in rows:
        text = row["text"]
        preview = _clip(text, allowance)
        result.append({**row, "text": preview, "truncated": len(text) > len(preview)})
    return result


class Memory:
    def __init__(self, store):
        self.store = store

    def record(self, event_key: str, role: str, text: str, day: date | str, kind: str = "text") -> dict:
        return self.store.record_message(event_key, role, text, day.isoformat() if isinstance(day, date) else day, kind)

    def save_fact(self, key: str, value) -> dict:
        return self.store.save_memory_fact(key, value)

    def context(self, query: str, today: date, *, fact_budget: int | None = None) -> dict:
        day = today.isoformat()
        recent = self.store.recent_messages(40, day, successful_inputs_only=True)
        recent_ids = {row["id"] for row in recent}
        relevant = [row for row in self.store.search_messages(query, 60, day, successful_inputs_only=True)
                    if row["id"] not in recent_ids][:20]
        context_facts = ranked(self.store.memory_facts(None), query, 60)
        if fact_budget is not None:
            context_facts = [{**fact, "value": _clip(fact["value"], 1000)}
                             if isinstance(fact.get("value"), str) else fact for fact in context_facts]
            while context_facts and len(_serialized(context_facts)) > fact_budget:
                context_facts.pop()
        result = {"recent_messages": _messages(recent, 70000), "relevant_history": _messages(relevant, 30000),
                  "facts": context_facts, "stored_messages": self.store.message_count()}
        if len(_serialized(result)) > 120000:
            result["recent_messages"] = _messages(recent, 60000)
            result["relevant_history"] = _messages(relevant, 20000)
        return result
