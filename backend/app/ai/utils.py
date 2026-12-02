"""AI 输出处理工具函数"""

import ast
import json
import re


def clean_think_tags(text: str) -> str:
    """清理 AI 输出中的 <think> 标签"""
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    text = re.sub(r'<think>|</think>', '', text)
    return text.strip()


def _try_parse_json(json_str: str):
    candidate = json_str.strip().strip("\ufeff")
    if not candidate:
        raise ValueError("empty json")

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    try:
        return ast.literal_eval(candidate)
    except (ValueError, SyntaxError):
        pass

    open_brackets = candidate.count("[") - candidate.count("]")
    open_braces = candidate.count("{") - candidate.count("}")
    repaired = candidate + "]" * max(0, open_brackets) + "}" * max(0, open_braces)
    if repaired != candidate:
        return json.loads(repaired)

    raise ValueError("not json")


def _code_block_candidates(text: str) -> list[str]:
    return [
        match.group(1)
        for match in re.finditer(r"```(?:[a-zA-Z0-9_-]+)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    ]


def _balanced_json_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    for start, char in enumerate(text):
        if char not in "{[":
            continue
        expected_close = "}" if char == "{" else "]"
        stack = [expected_close]
        in_string = False
        quote = ""
        escaped = False
        for index in range(start + 1, len(text)):
            current = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == quote:
                    in_string = False
                continue
            if current in ('"', "'"):
                in_string = True
                quote = current
                continue
            if current in "{[":
                stack.append("}" if current == "{" else "]")
            elif stack and current == stack[-1]:
                stack.pop()
                if not stack:
                    candidates.append(text[start:index + 1])
                    break
        if candidates:
            break
    return candidates


def extract_json(text: str) -> dict:
    """从 AI 输出中提取 JSON，兼容代码块、正文嵌入 JSON 和常见 Python dict 形态。"""
    raw_text = text or ""
    candidates = [raw_text]
    candidates.extend(_code_block_candidates(raw_text))
    candidates.extend(_balanced_json_candidates(raw_text))

    seen: set[str] = set()
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            return _try_parse_json(candidate)
        except (json.JSONDecodeError, ValueError, SyntaxError):
            continue

    return {"raw_text": raw_text}
