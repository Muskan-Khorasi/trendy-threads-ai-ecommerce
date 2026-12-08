from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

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

    @override_settings(BEDROCK_KNOWLEDGE_BASE_ID="")
    def test_missing_config_does_not_call_bedrock(self, mock_get_client):
        result = services.query_knowledge_base("Do you ship to Canada?")

        mock_get_client.assert_not_called()
        self.assertIn("isn't fully set up", result["reply"])
        self.assertEqual(result["sources"], [])
