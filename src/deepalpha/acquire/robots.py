"""Parse robots groups and decide access using longest byte-length matches."""
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit


def escapes(value):
    return re.sub(r"%[a-fA-F0-9]{2}", lambda m: m[0].upper(), value)


def parse_rules(body, agent):
    groups = []
    names, rules = [], []
    for line in body[:524288].decode("utf-8-sig", "replace").splitlines():
        name, sep, value = line.partition("#")[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if not sep:
            continue
        if name == "user-agent":
            if rules:
                groups.append((names, rules))
                names, rules = [], []
            names.append(value.lower())
        elif names and name in ("allow", "disallow", "crawl-delay"):
            rules.append((name, value))
    groups.append((names, rules))
    token = agent.split("/")[0].lower()
    selected = token if any(token in names for names, _ in groups) else "*"
    delay = 0
    patterns = []
    for names, rules in groups:
        if selected not in names:
            continue
        for name, value in rules:
            if name == "crawl-delay":
                try:
                    number = Decimal(value)
                    if number.is_finite() and number >= 0:
                        delay = max(delay, float(min(number, 61)))
                except InvalidOperation:
                    pass
            elif value:
                patterns.append((name, escapes(value)))
    return {"rules": patterns, "delay": delay}


def matches(pattern, target):
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    first, *rest = pattern.split("*")
    if not target.startswith(first):
        return False
    pos = len(first)
    if not rest:
        return not anchored or pos == len(target)
    end = len(target)
    if anchored:
        suffix = rest.pop()
        end -= len(suffix)
        if end < pos or not target.endswith(suffix):
            return False
    for literal in rest:
        found = target.find(literal, pos, end)
        if found < 0:
            return False
        pos = found + len(literal)
    return True


def allows(policy, url):
    parts = urlsplit(url)
    if parts.path == "/robots.txt":
        return True
    if policy["delay"] > 60:
        return False
    target = escapes(parts.path + ("?" + parts.query if parts.query else ""))
    winners = ((len(pattern.encode()), name == "allow")
               for name, pattern in policy["rules"] if matches(pattern, target))
    return max(winners, default=(0, True))[1]
