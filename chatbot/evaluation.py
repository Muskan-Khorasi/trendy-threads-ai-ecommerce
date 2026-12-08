"""Score the support chatbot against a hand-checked question set (data/eval/)."""
import hashlib
import json
import logging
import re
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from django.utils.text import slugify

from chatbot import services
from products.embeddings import get_bedrock_runtime_client

logger = logging.getLogger(__name__)

DEFAULT_CASES_FILE = Path(settings.BASE_DIR) / "data" / "eval" / "chatbot_eval.jsonl"
DEFAULT_RESULTS_DIR = Path(settings.BASE_DIR) / "data" / "eval" / "results"

REQUIRED_FIELDS = ("id", "question", "must_include", "must_not_include", "expected_source", "answerable")
JUDGE_GRADES = ("correct", "partly correct", "wrong")

JUDGE_PROMPT = """You are grading a customer support chatbot for an online clothing store.

Question: {question}
{expectation}
Chatbot answer: {reply}

Grade the answer as correct, partly correct or wrong. Reply in exactly this format:
GRADE: <correct|partly correct|wrong>
REASON: <one short sentence>"""

UNANSWERABLE_EXPECTATION = (
    "Expected behaviour: the store documents cannot answer this. A correct answer says so "
    "and points the customer to the support team, without inventing details."
)


def load_cases(path: Path) -> list[dict]:
    cases = []
    with open(path, encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                case = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path} line {line_number}: not valid JSON ({error})") from error
            missing = [field for field in REQUIRED_FIELDS if field not in case]
            if missing:
                raise ValueError(f"{path} line {line_number}: missing {', '.join(missing)}")
            cases.append(case)
    return cases


def normalize_text(text: str) -> str:
    """Lower-case and make number ranges match whether written 2-4, 2–4 or 2 to 4."""
    text = text.lower().replace(" ", " ")
    text = re.sub("[‐-―−]", "-", text)
    text = re.sub(r"(\d)\s*(?:-|to)\s*(\d)", r"\1-\2", text)
    return re.sub(r"\s+", " ", text)


def _expected_sources(case: dict) -> list[str]:
    expected = case["expected_source"]
    if isinstance(expected, str):
        expected = [expected]
    return [name.lower() for name in expected if name]


def score_answer(case: dict, reply: str, sources: list[str]) -> dict:
    """Return pass/fail per check; None means the check does not apply to this case."""
    answer = normalize_text(reply)
    missing = [phrase for phrase in case["must_include"] if normalize_text(phrase) not in answer]
    forbidden = [phrase for phrase in case["must_not_include"] if normalize_text(phrase) in answer]
    # Error replies mention the support team, so they would otherwise pass as a refusal.
    is_error = reply in services._ERROR_REPLIES

    score = {"facts": None, "source": None, "refusal": None,
             "missing": missing, "forbidden": forbidden, "error": is_error}
    if case["answerable"]:
        score["facts"] = not is_error and not missing and not forbidden
        expected = _expected_sources(case)
        if expected:
            cited = {name.lower() for name in sources}
            score["source"] = not is_error and any(name in cited for name in expected)
    else:
        score["refusal"] = not is_error and "support" in answer and not forbidden
    return score


def _judge_expectation(case: dict) -> str:
    if not case["answerable"]:
        return UNANSWERABLE_EXPECTATION
    lines = ["Facts the answer must contain: " + "; ".join(case["must_include"])]
    if case["must_not_include"]:
        lines.append("Things the answer must not say: " + "; ".join(case["must_not_include"]))
    return "\n".join(lines)


def judge_answer(case: dict, reply: str) -> dict:
    """Ask Nova Micro (Converse API) to grade one answer against the expected facts."""
    prompt = JUDGE_PROMPT.format(
        question=case["question"], expectation=_judge_expectation(case), reply=reply
    )
    try:
        response = get_bedrock_runtime_client().converse(
            modelId=settings.BEDROCK_TEXT_MODEL_ID,
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 150, "temperature": 0},
        )
        text = response["output"]["message"]["content"][0]["text"]
    except Exception as error:
        logger.warning("Judge call failed: %s", type(error).__name__, exc_info=True)
        return {"grade": "error", "reason": type(error).__name__}

    # "partly correct" is listed first so it is not read as "correct".
    grade_match = re.search(r"grade:\s*(partly correct|correct|wrong)", text, re.IGNORECASE)
    reason_match = re.search(r"reason:\s*(.+)", text, re.IGNORECASE)
    return {
        "grade": grade_match.group(1).lower() if grade_match else "unclear",
        "reason": reason_match.group(1).strip() if reason_match else text.strip()[:200],
    }


def evaluate_case(case: dict, use_judge: bool = False) -> dict:
    answer = services.query_knowledge_base(case["question"])
    result = {
        "id": case["id"],
        "question": case["question"],
        "answerable": case["answerable"],
        "reply": answer["reply"],
        "sources": answer["sources"],
        **score_answer(case, answer["reply"], answer["sources"]),
    }
    if use_judge:
        result["judge"] = judge_answer(case, answer["reply"])
    return result


def summarise(results: list[dict]) -> dict:
    totals = {}
    for check in ("facts", "source", "refusal"):
        scored = [result[check] for result in results if result[check] is not None]
        totals[check] = {"passed": sum(scored), "total": len(scored)}
    judged = [result["judge"]["grade"] for result in results if "judge" in result]
    if judged:
        totals["judge"] = {grade: judged.count(grade) for grade in (*JUDGE_GRADES, "unclear", "error")}
        totals["judge"]["total"] = len(judged)
    totals["errors"] = sum(1 for result in results if result["error"])
    return totals


def format_totals(totals: dict) -> str:
    parts = [f"{check} {totals[check]['passed']}/{totals[check]['total']}"
             for check in ("facts", "source", "refusal")]
    if "judge" in totals:
        parts.append(f"judge correct {totals['judge']['correct']}/{totals['judge']['total']}")
    return ", ".join(parts)


def run_config(cases_file: Path, use_judge: bool) -> dict:
    """The settings a run used, so reports from different runs can be compared."""
    config = {
        "cases_file": Path(cases_file).name,
        "model": settings.BEDROCK_MODEL_ARN or settings.BEDROCK_TEXT_MODEL_ID,
        "number_of_results": settings.CHATBOT_KB_NUMBER_OF_RESULTS,
        "prompt_sha256": hashlib.sha256(services.RAG_PROMPT_TEMPLATE.encode("utf-8")).hexdigest()[:12],
    }
    if use_judge:
        config["judge_model"] = settings.BEDROCK_TEXT_MODEL_ID
    return config


def save_report(report: dict, results_dir: Path) -> Path:
    results_dir = Path(results_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"{report['date']}-{report['label']}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def clean_label(label: str) -> str:
    return slugify(label) or "run"


def today() -> str:
    return timezone.localdate().isoformat()
