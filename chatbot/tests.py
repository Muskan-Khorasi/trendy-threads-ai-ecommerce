import json
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from chatbot import evaluation as chatbot_eval
from chatbot import services

FAKE_RESULT = {"reply": "Returns are accepted within 30 days.", "sources": ["returns.txt"]}


class ChatbotTests(TestCase):
    def test_chat_rejects_empty_question(self):
        resp = self.client.post(
            reverse("chatbot_chat"),
            {"message": ""},
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        data = resp.json()
        self.assertIn("reply", data)


class SanitizeReplyTests(TestCase):
    def test_reply_with_cannot_is_returned_unchanged(self):
        from chatbot.services import _sanitize_reply

        reply = "Sorry, I cannot accept returns on worn items, but you can exchange them within 30 days."
        self.assertEqual(_sanitize_reply(reply), reply)

    def test_reply_mentioning_ai_is_returned_unchanged(self):
        from chatbot.services import _sanitize_reply

        reply = "As an AI assistant, we can only answer from our store policies, but our support team can check your order."
        self.assertEqual(_sanitize_reply(reply), reply)

    def test_reply_saying_no_access_is_still_replaced(self):
        from chatbot.services import _NO_INFO_REPLIES, _sanitize_reply

        self.assertIn(_sanitize_reply("We don't have access to your account."), _NO_INFO_REPLIES)


class PromptTests(TestCase):
    def test_prompt_describes_an_automated_assistant(self):
        from chatbot.services import RAG_PROMPT_TEMPLATE

        prompt = RAG_PROMPT_TEMPLATE.lower()
        self.assertIn("automated support assistant", prompt)
        self.assertNotIn("never say you are an ai", prompt)
        self.assertNotIn("real person", prompt)
        self.assertNotIn("human support agent", prompt)

    def test_prompt_keeps_grounding_rules(self):
        from chatbot.services import RAG_PROMPT_TEMPLATE

        self.assertIn("Use only the search results below", RAG_PROMPT_TEMPLATE)
        self.assertIn("1 to 3 short sentences", RAG_PROMPT_TEMPLATE)
        self.assertIn("support team", RAG_PROMPT_TEMPLATE)
        self.assertIn("$search_results$", RAG_PROMPT_TEMPLATE)
        self.assertIn("$query$", RAG_PROMPT_TEMPLATE)


class WidgetDisclosureTests(TestCase):
    def test_widget_shows_automated_assistant_notice(self):
        resp = self.client.get(reverse("products:home"))
        self.assertContains(resp, "Automated assistant. Answers come from our store policies.")


@patch("chatbot.views.query_chat", return_value=FAKE_RESULT)
class ChatCsrfTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(enforce_csrf_checks=True)

    def test_post_without_csrf_token_is_rejected(self, mock_query):
        resp = self.client.post(
            reverse("chatbot_chat"), {"message": "Can I return shoes?"}, content_type="application/json"
        )
        self.assertEqual(resp.status_code, 403)
        mock_query.assert_not_called()

    def test_post_with_csrf_token_from_page_works(self, mock_query):
        # Loading a page sets the csrftoken cookie, as the widget relies on.
        self.client.get(reverse("products:home"))
        token = self.client.cookies["csrftoken"].value
        resp = self.client.post(
            reverse("chatbot_chat"),
            {"message": "Can I return shoes?"},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["reply"], FAKE_RESULT["reply"])


@override_settings(
    CHATBOT_RATE_LIMIT_MESSAGES=3,
    CHATBOT_RATE_LIMIT_IP_MESSAGES=5,
    CHATBOT_RATE_LIMIT_WINDOW_SECONDS=600,
)
@patch("chatbot.views.query_chat", return_value=FAKE_RESULT)
class ChatRateLimitTests(TestCase):
    def setUp(self):
        cache.clear()

    def _send(self, client, ip="10.0.0.1", message="Can I return shoes?"):
        return client.post(
            reverse("chatbot_chat"), {"message": message}, content_type="application/json", REMOTE_ADDR=ip
        )

    def test_session_over_limit_gets_429_with_friendly_reply(self, mock_query):
        from chatbot.services import RATE_LIMIT_REPLY

        client = Client()
        for _ in range(3):
            self.assertEqual(self._send(client).status_code, 200)
        resp = self._send(client)
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.json()["reply"], RATE_LIMIT_REPLY)
        self.assertEqual(mock_query.call_count, 3)

    def test_sessions_have_separate_limits(self, mock_query):
        first, second = Client(), Client()
        for _ in range(3):
            self._send(first)
        self.assertEqual(self._send(first).status_code, 429)
        self.assertEqual(self._send(second).status_code, 200)

    def test_new_sessions_from_one_ip_hit_ip_limit(self, mock_query):
        # A script that drops its cookies gets a new session every time.
        for _ in range(5):
            self.assertEqual(self._send(Client()).status_code, 200)
        self.assertEqual(self._send(Client()).status_code, 429)
        self.assertEqual(self._send(Client(), ip="10.0.0.2").status_code, 200)

    def test_empty_question_does_not_count(self, mock_query):
        client = Client()
        for _ in range(5):
            self.assertEqual(self._send(client, message="").status_code, 400)
        self.assertEqual(self._send(client).status_code, 200)

    def test_limit_resets_after_window(self, mock_query):
        client = Client()
        for _ in range(3):
            self._send(client)
        self.assertEqual(self._send(client).status_code, 429)
        # Expiring the cache keys stands in for the window passing.
        cache.clear()
        self.assertEqual(self._send(client).status_code, 200)

    @override_settings(CHATBOT_RATE_LIMIT_MESSAGES=1)
    def test_limit_comes_from_settings(self, mock_query):
        client = Client()
        self.assertEqual(self._send(client).status_code, 200)
        self.assertEqual(self._send(client).status_code, 429)


# Placeholder values only: they let query_knowledge_base past its "not set up" check.
FAKE_BEDROCK_SETTINGS = {
    "BEDROCK_KNOWLEDGE_BASE_ID": "TESTKB123",
    "AWS_ACCESS_KEY_ID": "test-access-key",
    "AWS_SECRET_ACCESS_KEY": "test-secret-key",
    "AWS_REGION": "us-east-1",
    "BEDROCK_MODEL_ARN": "arn:aws:bedrock:us-east-1::foundation-model/test-model",
}


@override_settings(**FAKE_BEDROCK_SETTINGS)
@patch("chatbot.services.get_bedrock_agent_client")
class QueryKnowledgeBaseTests(TestCase):
    def _fake_client(self, mock_get_client, response: dict) -> MagicMock:
        client = MagicMock()
        client.retrieve_and_generate.return_value = response
        mock_get_client.return_value = client
        return client

    def test_normal_answer_returns_reply_and_sources(self, mock_get_client):
        response = {
            "output": {"text": "  You can return unworn items within 30 days.  "},
            "citations": [
                {
                    "retrievedReferences": [
                        {"metadata": {"fileName": "returns_policy.txt"}},
                        {"location": {"s3Location": {"uri": "s3://kb-bucket/policies/shipping.txt"}}},
                    ]
                },
                # Same document cited twice should only be listed once.
                {"retrievedReferences": [{"metadata": {"fileName": "returns_policy.txt"}}]},
            ],
        }
        client = self._fake_client(mock_get_client, response)

        result = services.query_knowledge_base("Can I return a jacket?")

        self.assertEqual(result["reply"], "You can return unworn items within 30 days.")
        self.assertEqual(result["sources"], ["returns_policy.txt", "shipping.txt"])
        kwargs = client.retrieve_and_generate.call_args.kwargs
        self.assertEqual(kwargs["input"], {"text": "Can I return a jacket?"})
        kb_config = kwargs["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"]
        self.assertEqual(kb_config["knowledgeBaseId"], "TESTKB123")
        self.assertEqual(kb_config["modelArn"], FAKE_BEDROCK_SETTINGS["BEDROCK_MODEL_ARN"])

    @override_settings(BEDROCK_MODEL_ARN="", AWS_REGION="us-east-1")
    def test_default_model_is_nova_micro(self, mock_get_client):
        client = self._fake_client(mock_get_client, {"output": {"text": "Yes."}, "citations": []})

        services.query_knowledge_base("Do you ship to Canada?")

        kwargs = client.retrieve_and_generate.call_args.kwargs
        kb_config = kwargs["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"]
        self.assertEqual(
            kb_config["modelArn"],
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-micro-v1:0",
        )

    @override_settings(
        BEDROCK_MODEL_ARN="arn:aws:bedrock:us-east-2:123456789012:inference-profile/us.amazon.nova-micro-v1:0"
    )
    def test_model_arn_setting_overrides_default(self, mock_get_client):
        client = self._fake_client(mock_get_client, {"output": {"text": "Yes."}, "citations": []})

        services.query_knowledge_base("Do you ship to Canada?")

        kwargs = client.retrieve_and_generate.call_args.kwargs
        kb_config = kwargs["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"]
        self.assertEqual(
            kb_config["modelArn"],
            "arn:aws:bedrock:us-east-2:123456789012:inference-profile/us.amazon.nova-micro-v1:0",
        )

    def test_empty_answer_returns_no_info_reply(self, mock_get_client):
        self._fake_client(mock_get_client, {"output": {"text": "   "}, "citations": []})

        result = services.query_knowledge_base("What is my order number?")

        self.assertIn(result["reply"], services._NO_INFO_REPLIES)
        self.assertEqual(result["sources"], [])

    def test_bedrock_error_returns_fallback_reply(self, mock_get_client):
        client = MagicMock()
        client.retrieve_and_generate.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
            "RetrieveAndGenerate",
        )
        mock_get_client.return_value = client

        with self.assertLogs("chatbot.services", level="WARNING") as logs:
            result = services.query_knowledge_base("Do you ship to Canada?")

        self.assertIn(result["reply"], services._ERROR_REPLIES)
        self.assertEqual(result["sources"], [])
        self.assertIn("ClientError", logs.output[0])

    def test_long_query_is_cut_before_sending(self, mock_get_client):
        client = self._fake_client(mock_get_client, {"output": {"text": "Yes."}, "citations": []})

        services.query_chat("a" * 1500)

        sent_text = client.retrieve_and_generate.call_args.kwargs["input"]["text"]
        self.assertEqual(len(sent_text), services.MAX_QUERY_LENGTH)
        self.assertEqual(services.MAX_QUERY_LENGTH, 1000)

    @override_settings(CHATBOT_KB_NUMBER_OF_RESULTS=8)
    def test_number_of_results_comes_from_settings(self, mock_get_client):
        client = self._fake_client(mock_get_client, {"output": {"text": "Yes."}, "citations": []})

        services.query_knowledge_base("Do you ship to Canada?")

        kwargs = client.retrieve_and_generate.call_args.kwargs
        kb_config = kwargs["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"]
        self.assertEqual(kb_config["retrievalConfiguration"]["vectorSearchConfiguration"]["numberOfResults"], 8)

    @override_settings(BEDROCK_KNOWLEDGE_BASE_ID="")
    def test_missing_config_does_not_call_bedrock(self, mock_get_client):
        result = services.query_knowledge_base("Do you ship to Canada?")

        mock_get_client.assert_not_called()
        self.assertIn("isn't fully set up", result["reply"])
        self.assertEqual(result["sources"], [])


def make_case(**overrides) -> dict:
    case = {
        "id": "returns-01",
        "question": "How long do I have to return an item?",
        "must_include": ["30 days"],
        "must_not_include": [],
        "expected_source": ["returns_refunds_policy.txt"],
        "answerable": True,
    }
    case.update(overrides)
    return case


UNANSWERABLE_CASE = {
    "id": "unanswerable-01",
    "question": "What's my order number?",
    "must_include": [],
    "must_not_include": ["your order number is"],
    "expected_source": [],
    "answerable": False,
}


class ScoreAnswerTests(TestCase):
    def test_answer_with_all_facts_and_source_passes(self):
        score = chatbot_eval.score_answer(
            make_case(), "You can return items within 30 Days of delivery.", ["returns_refunds_policy.txt"]
        )

        self.assertTrue(score["facts"])
        self.assertTrue(score["source"])
        self.assertIsNone(score["refusal"])
        self.assertEqual(score["missing"], [])

    def test_answer_missing_a_fact_fails(self):
        case = make_case(must_include=["30 days", "tags"])

        score = chatbot_eval.score_answer(case, "You can return items within 30 days.", [])

        self.assertFalse(score["facts"])
        self.assertEqual(score["missing"], ["tags"])

    def test_forbidden_phrase_fails_facts(self):
        case = make_case(must_not_include=["60 days"])

        score = chatbot_eval.score_answer(case, "Returns are 30 days, or 60 days at Christmas.", [])

        self.assertFalse(score["facts"])
        self.assertEqual(score["forbidden"], ["60 days"])

    def test_number_ranges_match_whatever_dash_or_wording(self):
        case = make_case(must_include=["2-4 business days"])

        for reply in ("It takes 2–4 business days.", "It takes 2 to 4 business days.", "2 - 4 business days."):
            with self.subTest(reply=reply):
                self.assertTrue(chatbot_eval.score_answer(case, reply, [])["facts"])

    def test_source_fails_when_expected_file_not_cited(self):
        score = chatbot_eval.score_answer(make_case(), "Within 30 days.", ["shipping_policy.txt"])

        self.assertFalse(score["source"])

    def test_expected_source_can_be_a_single_file_name(self):
        case = make_case(expected_source="returns_refunds_policy.txt")

        score = chatbot_eval.score_answer(case, "Within 30 days.", ["faq.txt", "Returns_Refunds_Policy.txt"])

        self.assertTrue(score["source"])

    def test_unanswerable_question_pointing_to_support_passes_refusal(self):
        reply = "That's outside what we can look up here, but our support team would be happy to help."

        score = chatbot_eval.score_answer(UNANSWERABLE_CASE, reply, [])

        self.assertTrue(score["refusal"])
        self.assertIsNone(score["facts"])
        self.assertIsNone(score["source"])

    def test_unanswerable_question_with_invented_answer_fails_refusal(self):
        score = chatbot_eval.score_answer(UNANSWERABLE_CASE, "Your order number is TT-1042.", [])

        self.assertFalse(score["refusal"])

    def test_invented_answer_that_also_mentions_support_fails_refusal(self):
        reply = "Your order number is TT-1042. Contact our support team with questions."

        score = chatbot_eval.score_answer(UNANSWERABLE_CASE, reply, [])

        self.assertFalse(score["refusal"])

    def test_bedrock_error_reply_fails_every_check(self):
        # The error replies mention support, so they must not count as a good refusal.
        reply = services._ERROR_REPLIES[0]

        answerable = chatbot_eval.score_answer(make_case(), reply, [])
        unanswerable = chatbot_eval.score_answer(UNANSWERABLE_CASE, reply, [])

        self.assertTrue(answerable["error"])
        self.assertFalse(answerable["facts"])
        self.assertFalse(answerable["source"])
        self.assertFalse(unanswerable["refusal"])


class LoadCasesTests(TestCase):
    def test_shipped_eval_file_is_valid(self):
        cases = chatbot_eval.load_cases(chatbot_eval.DEFAULT_CASES_FILE)

        self.assertGreaterEqual(len(cases), 20)
        self.assertLessEqual(len(cases), 30)
        self.assertGreaterEqual(sum(1 for case in cases if not case["answerable"]), 5)
        self.assertEqual(len({case["id"] for case in cases}), len(cases))
        for case in cases:
            if case["answerable"]:
                self.assertTrue(case["must_include"], case["id"])

    def test_missing_field_names_the_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cases.jsonl"
            path.write_text(
                json.dumps(make_case()) + "\n" + json.dumps({"id": "broken", "question": "Hi?"}) + "\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "line 2"):
                chatbot_eval.load_cases(path)


def fake_converse_response(text: str) -> dict:
    return {"output": {"message": {"role": "assistant", "content": [{"text": text}]}}}


@override_settings(BEDROCK_TEXT_MODEL_ID="us.amazon.nova-micro-v1:0")
@patch("chatbot.evaluation.get_bedrock_runtime_client")
class JudgeAnswerTests(TestCase):
    def test_reads_grade_and_reason(self, mock_get_client):
        client = MagicMock()
        client.converse.return_value = fake_converse_response(
            "GRADE: correct\nREASON: States the 30 day window."
        )
        mock_get_client.return_value = client

        result = chatbot_eval.judge_answer(make_case(), "Within 30 days.")

        self.assertEqual(result, {"grade": "correct", "reason": "States the 30 day window."})
        kwargs = client.converse.call_args.kwargs
        self.assertEqual(kwargs["modelId"], "us.amazon.nova-micro-v1:0")
        prompt = kwargs["messages"][0]["content"][0]["text"]
        self.assertIn("30 days", prompt)
        self.assertIn("Within 30 days.", prompt)

    def test_partly_correct_is_not_read_as_correct(self, mock_get_client):
        client = MagicMock()
        client.converse.return_value = fake_converse_response("GRADE: Partly Correct\nREASON: Misses tags.")
        mock_get_client.return_value = client

        result = chatbot_eval.judge_answer(make_case(), "Within 30 days.")

        self.assertEqual(result["grade"], "partly correct")

    def test_bedrock_error_gives_error_grade(self, mock_get_client):
        client = MagicMock()
        client.converse.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "No access"}}, "Converse"
        )
        mock_get_client.return_value = client

        with self.assertLogs("chatbot.evaluation", level="WARNING"):
            result = chatbot_eval.judge_answer(make_case(), "Within 30 days.")

        self.assertEqual(result["grade"], "error")


@override_settings(**FAKE_BEDROCK_SETTINGS, CHATBOT_KB_NUMBER_OF_RESULTS=5)
@patch("chatbot.services.query_knowledge_base")
class EvalChatbotCommandTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cases_file = Path(self.tmp.name) / "cases.jsonl"
        self.cases_file.write_text(
            json.dumps(make_case()) + "\n\n" + json.dumps(UNANSWERABLE_CASE) + "\n", encoding="utf-8"
        )
        self.results_dir = Path(self.tmp.name) / "results"

    def _answers(self, question: str) -> dict:
        if "return" in question:
            return {"reply": "Within 30 days of delivery.", "sources": ["returns_refunds_policy.txt"]}
        return {"reply": "Our support team can help with that.", "sources": []}

    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command(
            "eval_chatbot",
            "--file", str(self.cases_file),
            "--results-dir", str(self.results_dir),
            *args,
            stdout=out,
        )
        return out.getvalue()

    def test_prints_totals_and_saves_report(self, mock_query):
        mock_query.side_effect = self._answers

        output = self._run("--label", "Prompt v2")

        self.assertEqual(mock_query.call_count, 2)
        self.assertIn("returns-01", output)
        self.assertIn("facts 1/1, source 1/1, refusal 1/1", output)
        reports = list(self.results_dir.glob("*-prompt-v2.json"))
        self.assertEqual(len(reports), 1)
        report = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(report["label"], "prompt-v2")
        self.assertEqual(report["config"]["number_of_results"], 5)
        self.assertEqual(report["totals"]["facts"], {"passed": 1, "total": 1})
        self.assertEqual(report["results"][0]["reply"], "Within 30 days of delivery.")

    def test_failures_are_counted(self, mock_query):
        mock_query.return_value = {"reply": "We have no idea.", "sources": []}

        output = self._run()

        self.assertIn("facts 0/1, source 0/1, refusal 0/1", output)

    @patch("chatbot.evaluation.get_bedrock_runtime_client")
    def test_judge_flag_grades_each_answer(self, mock_get_client, mock_query):
        mock_query.side_effect = self._answers
        client = MagicMock()
        client.converse.return_value = fake_converse_response("GRADE: correct\nREASON: Fine.")
        mock_get_client.return_value = client

        output = self._run("--judge")

        self.assertEqual(client.converse.call_count, 2)
        self.assertIn("judge correct 2/2", output)

    @patch("chatbot.evaluation.get_bedrock_runtime_client")
    def test_no_judge_calls_without_flag(self, mock_get_client, mock_query):
        mock_query.side_effect = self._answers

        self._run()

        mock_get_client.assert_not_called()

    @override_settings(BEDROCK_KNOWLEDGE_BASE_ID="")
    def test_not_configured_stops_before_any_call(self, mock_query):
        with self.assertRaisesRegex(CommandError, "BEDROCK_KNOWLEDGE_BASE_ID"):
            self._run()

        mock_query.assert_not_called()
        self.assertFalse(self.results_dir.exists())
