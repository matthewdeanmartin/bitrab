"""Parser and evaluator for GitLab ``rules: if`` expressions.

Grammar, loosest binding first::

    or         := and ( "||" and )*
    and        := unary ( "&&" unary )*
    unary      := "!" unary | comparison
    comparison := primary ( ("==" | "!=" | "=~" | "!~") primary )?
    primary    := "(" or ")" | $VAR | "text" | 'text' | null | /regex/flags

An expression that does not parse raises.  GitLab rejects such a pipeline, and
treating it as "no match" would silently drop the job.

Unset and empty variables compare equal to both ``null`` and ``""``.  Bitrab sets
variables such as ``CI_COMMIT_TAG`` to an empty string where GitLab leaves them
unset, so telling the two apart would break ``$CI_COMMIT_TAG == null``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache

from bitrab.exceptions import GitlabRunnerError

TOKEN_RE = re.compile(
    r"""
    (?P<op>&&|\|\||==|!=|=~|!~|!|\(|\))
    | (?P<variable>\$\w+|\$\{\w+\})
    | (?P<string>"[^"]*"|'[^']*')
    | (?P<regex>/(?:\\.|[^/\\])*/[imsU]*)
    | (?P<null>null\b)
    """,
    re.VERBOSE,
)
REGEX_LITERAL_RE = re.compile(r"/(?P<body>(?:\\.|[^/\\])*)/(?P<flags>[imsU]*)", re.DOTALL)
REGEX_FLAGS = {"i": re.IGNORECASE, "m": re.MULTILINE, "s": re.DOTALL}
COMPARISONS = {"==", "!=", "=~", "!~"}

Value = str | bool | re.Pattern[str] | None
Token = tuple[str, str]


@lru_cache(maxsize=512)
def compile_regex_literal(literal: str) -> re.Pattern[str] | None:
    """Compile ``/body/flags``; return None when *literal* is not in that form."""
    match = REGEX_LITERAL_RE.fullmatch(literal)
    if match is None:
        return None
    flags = re.RegexFlag(0)
    for flag in match.group("flags"):
        flags |= REGEX_FLAGS.get(flag, re.RegexFlag(0))
    # RE2 spells end-of-text \z; Python before 3.14 only knows \Z.
    body = match.group("body").replace(r"\/", "/").replace(r"\z", r"\Z")
    try:
        return re.compile(body, flags)
    except re.error as exc:
        raise GitlabRunnerError(f"Invalid regular expression {literal}: {exc}") from exc


@lru_cache(maxsize=512)
def tokenize(expression: str) -> tuple[Token, ...]:
    """Split *expression* into ``(kind, text)`` tokens."""
    tokens: list[Token] = []
    position = 0
    while position < len(expression):
        if expression[position].isspace():
            position += 1
            continue
        match = TOKEN_RE.match(expression, position)
        if match is None or match.lastgroup is None:
            raise GitlabRunnerError(f"Invalid rules expression {expression!r} at {expression[position:]!r}")
        tokens.append((match.lastgroup, match.group()))
        position = match.end()
    return tuple(tokens)


class ExpressionParser:
    """Recursive-descent evaluator over one tokenized expression."""

    def __init__(self, expression: str, env: Mapping[str, str]) -> None:
        self.expression = expression
        self.env = env
        self.tokens = tokenize(expression)
        self.position = 0

    def evaluate(self) -> bool:
        """Evaluate the whole expression to a boolean."""
        result = self.parse_or()
        if self.position != len(self.tokens):
            raise self.error(f"unexpected {self.tokens[self.position][1]!r}")
        return bool(result)

    def error(self, detail: str) -> GitlabRunnerError:
        return GitlabRunnerError(f"Invalid rules expression {self.expression!r}: {detail}")

    def accept(self, *operators: str) -> str | None:
        """Consume and return the next token if it is one of *operators*."""
        if self.position < len(self.tokens):
            kind, text = self.tokens[self.position]
            if kind == "op" and text in operators:
                self.position += 1
                return text
        return None

    # Both operands are always parsed: short-circuiting would leave tokens unread.
    def parse_or(self) -> Value:
        result = self.parse_and()
        while self.accept("||"):
            right = self.parse_and()
            result = bool(result) or bool(right)
        return result

    def parse_and(self) -> Value:
        result = self.parse_unary()
        while self.accept("&&"):
            right = self.parse_unary()
            result = bool(result) and bool(right)
        return result

    def parse_unary(self) -> Value:
        if self.accept("!"):
            return not self.parse_unary()
        return self.parse_comparison()

    def parse_comparison(self) -> Value:
        left = self.parse_primary()
        operator = self.accept(*COMPARISONS)
        if operator is None:
            return left
        right = self.parse_primary()
        if operator in {"==", "!="}:
            return ((left or "") == (right or "")) is (operator == "==")
        return self.regex_matches(left, right) is (operator == "=~")

    def parse_primary(self) -> Value:
        if self.accept("("):
            result = self.parse_or()
            if not self.accept(")"):
                raise self.error("missing ')'")
            return result
        if self.position >= len(self.tokens):
            raise self.error("unexpected end of expression")
        kind, text = self.tokens[self.position]
        self.position += 1
        if kind == "variable":
            return self.env.get(text.strip("${}"))
        if kind == "string":
            return text[1:-1]
        if kind == "regex":
            return compile_regex_literal(text)
        if kind == "null":
            return None
        raise self.error(f"unexpected {text!r}")

    def regex_matches(self, left: Value, right: Value) -> bool:
        pattern = compile_regex_literal(right) if isinstance(right, str) else right
        if not isinstance(pattern, re.Pattern):
            raise self.error("the right side of =~ and !~ must be a /regex/ or a variable holding one")
        return pattern.search(left if isinstance(left, str) else "") is not None


def evaluate_expression(expression: str, env: Mapping[str, str]) -> bool:
    """Evaluate a ``rules: if`` expression against *env*."""
    return ExpressionParser(expression, env).evaluate()
