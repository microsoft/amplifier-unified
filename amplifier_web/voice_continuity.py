"""Spoken task-continuity intent classification, safe inline side-task math,
and persistent on-screen task status platter formatting.

Keeps voice calls open across pause -> inline side-task -> resume -> cancel/discard
transitions while preserving Amplifier's native conversation.pause / conversation.resume /
conversation.stop invariants.
"""
from __future__ import annotations

import ast
import math
import operator
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

# Polite "no" phrases that must never trigger correction or cancel intents.
_POLITE_NO_PREFIX_RE = re.compile(
    r"^no(?:[,\s]+(?:thanks|thank\s+you|worries|problem|probs|big\s+deal|rush))\b",
    re.I,
)

# Meta-questions about pausing/resuming/cancelling must never execute task controls.
_META_QUESTION_PREFIX_RE = re.compile(
    r"^(?:how\s+(?:do|can|should|would)\s+(?:i|we|you)|how\s+to|"
    r"what\s+(?:does|is|'s|do|are)|why\s+(?:did|does|do|is|would)|"
    r"when\s+(?:does|do|should|is)|(?:can|could|would)\s+you\s+explain|explain)\b",
    re.I,
)

_NEUTRAL_PREFIX_RE = re.compile(
    r"^(?:(?:ok(?:ay)?|alright|all\s+right|yeah|yep|yes|hey|uh|um|well|now|so|please|"
    r"go\s+ahead\s+and|go\s+and|can\s+you|could\s+you|would\s+you|let'?s(?:\s+just)?|just)"
    r"(?:[,\s]+|$))+",
    re.I,
)

_CORRECTION_PREFIX_RE = re.compile(
    r"^(?:(?:actually(?:\s*,?\s*no)?|wait(?:\s*,?\s*no)?|hold\s+on(?:\s*,?\s*no)?|"
    r"sorry(?:\s*,?\s*no)?|never\s*mind)"
    r"(?:[,\s.;:—–-]+|$))+",
    re.I,
)

_BARE_NO_CORRECTION_RE = re.compile(
    r"^no(?:[,\s.;:—–-]+)+(?=(?:actually|wait|hold|sorry|never|pause|resume|unpause|"
    r"continue|cancel|stop|abort|scrap|kill|discard|put)\b)",
    re.I,
)

_TRAILING_POLITE_RE = re.compile(
    r"(?:[,\s]+(?:please|for\s+me|for\s+a\s+(?:second|sec|moment)|for\s+now|right\s+now|now))+[.!]*$",
    re.I,
)

_TASK_OBJ = r"(?:that|it|this|the\s+task|the\s+run|the\s+work|work|working|current\s+task|everything)"

# Pause patterns
_PAUSE_HEAD = (
    rf"(?:pause(?:\s+{_TASK_OBJ})?|"
    r"hold\s+(?:that|the\s+task|the\s+run|work)|"
    r"put\s+(?:that|it|this|the\s+task|the\s+run|work)\s+on\s+hold)"
    r"(?:\s+for\s+(?:a\s+(?:second|sec|moment)|now))?"
)
_PAUSE_STANDALONE_RE = re.compile(rf"^{_PAUSE_HEAD}[.!]*$", re.I)
_PAUSE_COMPOUND_RE = re.compile(
    rf"^{_PAUSE_HEAD}(?:\s*(?:[.;:—–-]+|,(?:\s*(?:and(?:\s+then)?|then))?)\s*|"
    r"\s+(?:and(?:\s+then)?|then)\s+)(.+)$",
    re.I,
)

# Resume patterns
_RESUME_STANDALONE_RE = re.compile(
    rf"^(?:(?:resume|unpause|continue)(?:\s+{_TASK_OBJ})?|"
    rf"(?:keep\s+going|carry\s+on)(?:\s+with\s+{_TASK_OBJ})?|"
    r"pick\s+(?:back\s+up|(?:it|that)\s+back\s+up|up\s+where\s+(?:we|you)\s+left\s+off))[.!]*$",
    re.I,
)

# Cancel / discard patterns
_CANCEL_HEAD = rf"(?:cancel|stop|abort|scrap|kill|discard)(?:\s+{_TASK_OBJ})?"
_CANCEL_STANDALONE_RE = re.compile(rf"^{_CANCEL_HEAD}[.!]*$", re.I)
_CANCEL_GENERIC_TAIL_RE = re.compile(
    r"^(?:(?:discard|cancel|stop|abort|scrap|kill|delete|drop|clear|undo)(?:\s+(?:that|it|this|them|everything|all\s+of\s+it))?|"
    r"throw\s+(?:that|it|this)\s+(?:away|out)|never\s*mind|forget\s+(?:that|it|about\s+it))[.!]*$",
    re.I,
)
_CANCEL_COMPOUND_RE = re.compile(
    rf"^{_CANCEL_HEAD}(?:\s*(?:[.;:—–-]+|,(?:\s*(?:and(?:\s+then)?|then))?)\s*|"
    r"\s+(?:and(?:\s+then)?|then)\s+)(.+)$",
    re.I,
)
_CLEANUP_CLAUSE_RE = re.compile(
    r"^(?:discard|close|delete|remove|revert|clean\s+up|undo|trash|clear|"
    r"throw\s+away|get\s+rid\s+of|drop)\s+\S+",
    re.I,
)

# Inline side-task arithmetic helpers
_MATH_WRAPPER_RE = re.compile(
    r"^(?:(?:can|could|would)\s+you\s+|please\s+|quick\s+question[,:\s]+|"
    r"(?:tell|give)\s+me\s+|what\s+is\s+|what's\s+|whats\s+|how\s+much\s+is\s+|"
    r"calculate\s+|compute\s+|solve\s+|evaluate\s+|figure\s+out\s+)+",
    re.I,
)
_WHAT_IS_SUFFIX_RE = re.compile(r"^what\s+(.+?)\s+is$", re.I)
_THOUSANDS_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?:\D|$))")
_NUM_TOKEN = r"\d+(?:\.\d+)?"
_PCT_OF_RE = re.compile(rf"({_NUM_TOKEN})\s*(?:%|percent)\s+of\s+({_NUM_TOKEN})", re.I)
_PCT_OFF_RE = re.compile(rf"({_NUM_TOKEN})\s*(?:%|percent)\s+off(?:\s+of)?\s+({_NUM_TOKEN})", re.I)
_PCT_MINUS_RE = re.compile(
    rf"({_NUM_TOKEN})\s*(?:minus|less|[-−–—])\s*({_NUM_TOKEN})\s*(?:%|percent\b)",
    re.I,
)
_PCT_PLUS_RE = re.compile(
    rf"({_NUM_TOKEN})\s*(?:plus|\+)\s*({_NUM_TOKEN})\s*(?:%|percent\b)",
    re.I,
)
_SAFE_MATH_CHARS_RE = re.compile(r"^[0-9.+\-*/%()\s]+$")

_MAX_AST_NODES = 64
_MAX_POW_BASE = Decimal("1e9")
_MAX_POW_EXP = Decimal("100")
_MAX_RESULT_ABS = Decimal("1e18")

_ACTIVE_STATUSES = frozenset({"working", "running", "starting"})
_ACTIVE_WORKER_STATUSES = frozenset({"working", "running", "starting", "queued", "pending"})


@dataclass(frozen=True)
class ContinuityIntent:
    kind: str  # "pause" | "resume" | "cancel"
    side_task: str = ""
    discard_target: str = ""
    correction: bool = False


@dataclass(frozen=True)
class SideTaskResult:
    expression: str
    answer: str
    summary: str


def _strip_leading_fillers(text: str) -> tuple[str, bool]:
    """Strip conversational, polite, and correction prefixes while tracking correction."""
    body = text
    correction = False
    for _ in range(8):
        if _POLITE_NO_PREFIX_RE.match(body):
            return body, correction
        m_corr = _CORRECTION_PREFIX_RE.match(body)
        if m_corr:
            correction = True
            body = body[m_corr.end():].strip()
            continue
        m_no = _BARE_NO_CORRECTION_RE.match(body)
        if m_no:
            correction = True
            body = body[m_no.end():].strip()
            continue
        m_neut = _NEUTRAL_PREFIX_RE.match(body)
        if m_neut:
            body = body[m_neut.end():].strip()
            continue
        break
    return body, correction


def classify_continuity_intent(text: str) -> ContinuityIntent | None:
    """Classify unambiguous spoken pause / resume / cancel-discard commands."""
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r"\s+", " ", text.strip())
    if not cleaned:
        return None
    if _POLITE_NO_PREFIX_RE.match(cleaned) or _META_QUESTION_PREFIX_RE.match(cleaned):
        return None

    body, correction = _strip_leading_fillers(cleaned)
    if not body or _POLITE_NO_PREFIX_RE.match(body) or _META_QUESTION_PREFIX_RE.match(body):
        return None

    # Standalone checks first (with trailing polite fillers stripped).
    stripped = _TRAILING_POLITE_RE.sub("", body).strip()

    if _PAUSE_STANDALONE_RE.fullmatch(stripped):
        return ContinuityIntent(kind="pause", correction=correction)

    if _RESUME_STANDALONE_RE.fullmatch(stripped):
        return ContinuityIntent(kind="resume", correction=correction)

    if _CANCEL_STANDALONE_RE.fullmatch(stripped):
        return ContinuityIntent(kind="cancel", correction=correction)

    # Compound pause + side-task (e.g. "pause that. Calculate 12,000 times 0.9").
    m_pause = _PAUSE_COMPOUND_RE.match(body)
    if m_pause:
        side = m_pause.group(1).strip()
        if side and re.search(r"[^\W_]", side):
            return ContinuityIntent(kind="pause", side_task=side, correction=correction)

    # Compound cancel + discard/cleanup (generic pronoun vs explicit app/file target).
    m_cancel = _CANCEL_COMPOUND_RE.match(body)
    if m_cancel:
        tail = m_cancel.group(1).strip()
        tail_clean = _TRAILING_POLITE_RE.sub("", tail).strip()
        if _CANCEL_GENERIC_TAIL_RE.fullmatch(tail_clean):
            return ContinuityIntent(kind="cancel", correction=correction)
        if _CLEANUP_CLAUSE_RE.match(tail_clean):
            target = tail_clean.rstrip(".!")
            return ContinuityIntent(kind="cancel", discard_target=target, correction=correction)

    return None


def _strip_thousands_commas(expr: str) -> str:
    prev = None
    out = expr
    while out != prev:
        prev = out
        out = _THOUSANDS_COMMA_RE.sub("", out)
    return out


def _format_display_expression(raw: str) -> str:
    display = re.sub(r"\s+", " ", raw.strip()).rstrip("?!.")
    display = re.sub(r"\b(?:multiplied\s+by|times)\b", "×", display, flags=re.I)
    display = re.sub(r"(?<=\d)\s*[*xX]\s*(?=\d)", " × ", display)
    display = re.sub(r"\b(?:divided\s+by|over)\b", "÷", display, flags=re.I)
    display = re.sub(r"\bminus\b", "−", display, flags=re.I)
    display = re.sub(r"\bplus\b", "+", display, flags=re.I)
    display = re.sub(r"\bpercent\b", "%", display, flags=re.I)
    display = re.sub(r"\s+%", "%", display)
    display = re.sub(r"\s+", " ", display).strip()
    return display


def _normalize_math_expression(raw: str) -> str | None:
    expr = _strip_thousands_commas(raw)
    expr = _PCT_OF_RE.sub(r"((\1 / 100) * \2)", expr)
    expr = _PCT_OFF_RE.sub(r"(\2 * (1 - (\1 / 100)))", expr)
    expr = _PCT_MINUS_RE.sub(r"(\1 * (1 - (\2 / 100)))", expr)
    expr = _PCT_PLUS_RE.sub(r"(\1 * (1 + (\2 / 100)))", expr)
    expr = expr.replace("×", "*").replace("÷", "/")
    expr = re.sub(r"[−–—]", "-", expr)
    expr = re.sub(r"\b(?:multiplied\s+by|times)\b", "*", expr, flags=re.I)
    expr = re.sub(r"\b(?:divided\s+by|over)\b", "/", expr, flags=re.I)
    expr = re.sub(r"\bplus\b", "+", expr, flags=re.I)
    expr = re.sub(r"\bminus\b", "-", expr, flags=re.I)
    expr = re.sub(r"\b(?:to\s+the\s+power\s+of|raised\s+to(?:\s+the\s+power\s+of)?)\b", "**", expr, flags=re.I)
    expr = re.sub(r"\bsquared\b", "** 2", expr, flags=re.I)
    expr = re.sub(r"\bcubed\b", "** 3", expr, flags=re.I)
    expr = expr.replace("^", "**")
    expr = re.sub(r"(?<=\d)\s*[xX]\s*(?=\d)", " * ", expr)
    expr = expr.strip()
    if not expr or not _SAFE_MATH_CHARS_RE.fullmatch(expr):
        return None
    return expr


_DECIMAL_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
}


def _eval_decimal_node(node: ast.AST) -> Decimal:
    if isinstance(node, ast.Constant):
        if type(node.value) not in (int, float):
            raise ValueError("unsupported constant")
        val = Decimal(str(node.value))
        if not val.is_finite():
            raise ValueError("non-finite")
        return val
    if isinstance(node, ast.UnaryOp):
        operand = _eval_decimal_node(node.operand)
        if isinstance(node.op, ast.UAdd):
            return operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise ValueError("unsupported unary op")
    if isinstance(node, ast.BinOp):
        left = _eval_decimal_node(node.left)
        right = _eval_decimal_node(node.right)
        if type(node.op) in _DECIMAL_BINOPS:
            result = _DECIMAL_BINOPS[type(node.op)](left, right)
        elif isinstance(node.op, ast.Div):
            if right == 0:
                raise ZeroDivisionError("division by zero")
            result = left / right
        elif isinstance(node.op, ast.FloorDiv):
            if right == 0:
                raise ZeroDivisionError("division by zero")
            result = left // right
        elif isinstance(node.op, ast.Mod):
            if right == 0:
                raise ZeroDivisionError("modulo by zero")
            result = left % right
        elif isinstance(node.op, ast.Pow):
            if abs(right) > _MAX_POW_EXP or abs(left) > _MAX_POW_BASE:
                raise OverflowError("exponent out of bounds")
            if left == 0 and right < 0:
                raise ZeroDivisionError("zero to negative power")
            if right == right.to_integral_value():
                result = left ** int(right)
            else:
                if left < 0:
                    raise ValueError("negative base with fractional exponent")
                fval = math.pow(float(left), float(right))
                if not math.isfinite(fval):
                    raise OverflowError("non-finite power")
                result = Decimal(str(round(fval, 10)))
        else:
            raise ValueError("unsupported binary op")
        if not result.is_finite() or abs(result) > _MAX_RESULT_ABS:
            raise OverflowError("result out of bounds")
        return result
    raise ValueError("unsupported node")


def _format_decimal_answer(value: Decimal) -> str:
    # Snap tiny decimal noise from division/pow before formatting.
    quantized = value.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    if quantized == 0:
        return "0"
    if quantized == quantized.to_integral_value():
        return f"{int(quantized):,}"
    rounded = quantized.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP).normalize()
    sign = "-" if rounded < 0 else ""
    abs_str = format(abs(rounded), "f")
    if "." in abs_str:
        int_part, frac_part = abs_str.split(".", 1)
        frac_part = frac_part.rstrip("0")
        int_formatted = f"{int(int_part):,}"
        return f"{sign}{int_formatted}.{frac_part}" if frac_part else f"{sign}{int_formatted}"
    return f"{sign}{int(abs_str):,}"


def evaluate_inline_side_task(text: str) -> SideTaskResult | None:
    """Safely evaluate spoken or written arithmetic via an AST-only evaluator."""
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r"\s+", " ", text.strip())
    if not cleaned or len(cleaned) > 200:
        return None

    stripped = cleaned
    for _ in range(4):
        updated = _MATH_WRAPPER_RE.sub("", stripped).strip()
        if updated == stripped:
            break
        stripped = updated
    stripped = stripped.rstrip("?!.").strip()
    m_what = _WHAT_IS_SUFFIX_RE.match(stripped)
    if m_what:
        stripped = m_what.group(1).strip()
    if not stripped:
        return None

    display_expr = _format_display_expression(stripped)
    normalized = _normalize_math_expression(stripped)
    if normalized is None:
        return None

    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError:
        return None

    nodes = list(ast.walk(tree))
    if len(nodes) > _MAX_AST_NODES:
        return None
    if not any(isinstance(node, ast.BinOp) for node in nodes):
        return None

    try:
        result = _eval_decimal_node(tree.body)
    except (ValueError, ZeroDivisionError, OverflowError, InvalidOperation, ArithmeticError):
        return None

    answer = _format_decimal_answer(result)
    return SideTaskResult(
        expression=display_expr,
        answer=answer,
        summary=f"{display_expr} = {answer}",
    )


def _concise_work_label(session: dict[str, Any]) -> str:
    activity = session.get("activity")
    if isinstance(activity, dict):
        label = re.sub(r"\s+", " ", str(activity.get("label") or "").strip())
        if label:
            return label[:57].rstrip() + "…" if len(label) > 60 else label
    execution = session.get("execution")
    if isinstance(execution, dict):
        current_id = execution.get("currentTurnId")
        turns = execution.get("turns") if isinstance(execution.get("turns"), list) else []
        current_turn = next((t for t in turns if isinstance(t, dict) and t.get("id") == current_id), None)
        if isinstance(current_turn, dict):
            raw = str(current_turn.get("title") or current_turn.get("summary") or "").strip()
            label = re.sub(r"\s+", " ", raw)
            if label:
                return label[:57].rstrip() + "…" if len(label) > 60 else label
    return ""


def format_task_status_platter(session: dict[str, Any] | None) -> tuple[str, str] | None:
    """Build (level, text) for the compact persistent on-screen task-status platter.

    Returns None when the session is completely idle with no pause marker,
    no active workers, and no queued messages.
    """
    if not isinstance(session, dict):
        return None

    status = str(session.get("status") or "").strip().lower()
    suspension = session.get("executionSuspension")
    susp_state = str(suspension.get("state") or "").strip().lower() if isinstance(suspension, dict) else ""

    workers = session.get("workers") if isinstance(session.get("workers"), list) else []
    active_workers = [
        w for w in workers
        if isinstance(w, dict) and str(w.get("status") or "").strip().lower() in _ACTIVE_WORKER_STATUSES
    ]

    queued = session.get("queuedMessages") if isinstance(session.get("queuedMessages"), dict) else {}
    queued_items = queued.get("items") if isinstance(queued.get("items"), list) else []
    queued_count = len(queued_items)
    queued_status = str(queued.get("status") or "ready").strip().lower()

    queued_suffix = ""
    if queued_count > 0:
        q_state = "held" if queued_status == "held" else "queued"
        queued_suffix = f" · {queued_count} {q_state}"

    worker_suffix = ""
    if active_workers:
        w_word = "worker" if len(active_workers) == 1 else "workers"
        worker_suffix = f" · {len(active_workers)} {w_word}"

    if status == "stopping":
        return "attention", f"Stopping task…{queued_suffix}"

    if status == "resuming" or susp_state == "resuming":
        return "working", f"Resuming task…{queued_suffix}"

    if status == "pausing" or susp_state == "pausing":
        return "working", f"Pausing task…{queued_suffix}"

    if status == "paused" or susp_state == "paused":
        return "attention", f"Task paused — say 'resume' or 'cancel'{queued_suffix}"

    if status in _ACTIVE_STATUSES:
        label = _concise_work_label(session)
        base = f"Working: {label}" if label else "Working…"
        return "working", f"{base}{worker_suffix}{queued_suffix}"

    if active_workers:
        w_word = "background worker" if len(active_workers) == 1 else "background workers"
        return "working", f"Working: {len(active_workers)} {w_word}{queued_suffix}"

    if queued_count > 0:
        q_word = "message" if queued_count == 1 else "messages"
        state_word = "held" if queued_status == "held" else "waiting"
        return "info", f"{queued_count} queued {q_word} {state_word}"

    return None
