from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from chatbot import evaluation


def _mark(value: bool | None) -> str:
    if value is None:
        return "-"
    return "PASS" if value else "FAIL"


class Command(BaseCommand):
    help = "Run the chatbot question set against Bedrock, print scores and save a JSON report."

    def add_arguments(self, parser):
        parser.add_argument("--label", default="run", help='Name for this run, e.g. "baseline" or "prompt-v2".')
        parser.add_argument("--file", default=str(evaluation.DEFAULT_CASES_FILE), help="Question set (.jsonl).")
        parser.add_argument("--results-dir", default=str(evaluation.DEFAULT_RESULTS_DIR))
        parser.add_argument("--judge", action="store_true",
                            help="Also ask BEDROCK_TEXT_MODEL_ID to grade each answer (one extra call each).")

    def handle(self, *args, **options):
        # Without these, every answer would be the "not set up" reply and the scores meaningless.
        if not (settings.BEDROCK_KNOWLEDGE_BASE_ID or "").strip() or not (settings.AWS_ACCESS_KEY_ID or "").strip():
            raise CommandError("Set BEDROCK_KNOWLEDGE_BASE_ID and the AWS credentials in .env first.")

        cases_file = Path(options["file"])
        try:
            cases = evaluation.load_cases(cases_file)
        except (OSError, ValueError) as error:
            raise CommandError(str(error)) from error

        use_judge = options["judge"]
        label = evaluation.clean_label(options["label"])
        self.stdout.write(f"Running {len(cases)} questions (label: {label})\n")
        self.stdout.write(f"{'id':<18} {'facts':<6} {'source':<7} {'refusal':<8} judge")

        results = []
        for case in cases:
            result = evaluation.evaluate_case(case, use_judge=use_judge)
            results.append(result)
            judge = result["judge"]["grade"] if use_judge else "-"
            self.stdout.write(
                f"{result['id']:<18} {_mark(result['facts']):<6} {_mark(result['source']):<7} "
                f"{_mark(result['refusal']):<8} {judge}"
            )
            if result["error"]:
                self.stdout.write("    Bedrock error (see log)")
            if result["missing"]:
                self.stdout.write(f"    missing: {', '.join(result['missing'])}")
            if result["forbidden"]:
                self.stdout.write(f"    should not say: {', '.join(result['forbidden'])}")

        totals = evaluation.summarise(results)
        report = {
            "label": label,
            "date": evaluation.today(),
            "config": evaluation.run_config(cases_file, use_judge),
            "totals": totals,
            "results": results,
        }
        path = evaluation.save_report(report, Path(options["results_dir"]))

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"Totals: {evaluation.format_totals(totals)}"))
        if totals["errors"]:
            self.stdout.write(self.style.WARNING(f"{totals['errors']} Bedrock errors; rerun before comparing scores."))
        self.stdout.write(f"Report saved to {path}")
