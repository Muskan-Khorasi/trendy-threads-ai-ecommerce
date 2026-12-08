import io
import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from products import embeddings
from products.models import Brand, Category, Product, ProductEmbedding, ProductVariant

MODEL_ID = "amazon.titan-embed-text-v2:0"
AWS_SETTINGS = {"AWS_ACCESS_KEY_ID": "test-key", "BEDROCK_EMBEDDING_MODEL_ID": MODEL_ID}

# Fake 3-dimension unit vectors stand in for Titan's 512 so we control which products match.
WARM = [1.0, 0.0, 0.0]
SUMMER = [0.0, 1.0, 0.0]
FORMAL = [0.0, 0.0, 1.0]


def make_product(name: str, description: str = "", colour: str = "Black", stock: int = 5) -> Product:
    brand, _ = Brand.objects.get_or_create(name="Northfield", country="UK")
    category, _ = Category.objects.get_or_create(name="Outerwear", slug="outerwear")
    product = Product.objects.create(name=name, description=description, brand=brand, category=category)
    ProductVariant.objects.create(
        product=product, size="M", color=colour, sku=f"{product.slug}-m", price=Decimal("49.00"), stock_qty=stock,
    )
    return product


def store_embedding(product: Product, vector: list[float], model_id: str = MODEL_ID) -> None:
    ProductEmbedding.objects.create(product=product, vector=vector, text_hash="x", model_id=model_id)


def client_error() -> ClientError:
    return ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "InvokeModel")


class BuildProductTextTests(TestCase):
    def test_text_includes_the_main_product_details(self):
        product = make_product("Trench Coat", "A classic coat.", colour="Camel")
        product.material_summary = "Cotton gabardine."
        product.care_summary = "Dry clean only"
        product.save()

        text = embeddings.build_product_text(product)

        self.assertIn("Trench Coat by Northfield.", text)
        self.assertIn("Category: Outerwear.", text)
        self.assertIn("A classic coat.", text)
        self.assertIn("Material: Cotton gabardine.", text)
        self.assertIn("Care: Dry clean only.", text)
        self.assertIn("Colours: Camel.", text)
        self.assertIn("Sizes: M.", text)


@override_settings(**AWS_SETTINGS)
class EmbedTextTests(TestCase):
    @patch("products.embeddings.get_bedrock_runtime_client")
    def test_sends_titan_request_and_returns_vector(self, get_client):
        client = MagicMock()
        client.invoke_model.return_value = {"body": io.BytesIO(json.dumps({"embedding": [0.6, 0.8]}).encode())}
        get_client.return_value = client

        vector = embeddings.embed_text("warm coat")

        self.assertEqual(vector, [0.6, 0.8])
        kwargs = client.invoke_model.call_args.kwargs
        self.assertEqual(kwargs["modelId"], MODEL_ID)
        self.assertEqual(json.loads(kwargs["body"]), {"inputText": "warm coat", "dimensions": 512, "normalize": True})

    @patch("products.embeddings.get_bedrock_runtime_client")
    def test_bedrock_error_raises_semantic_search_error(self, get_client):
        get_client.return_value.invoke_model.side_effect = client_error()
        with self.assertRaises(embeddings.SemanticSearchError):
            embeddings.embed_text("warm coat")

    @override_settings(AWS_ACCESS_KEY_ID="")
    @patch("products.embeddings.get_bedrock_runtime_client")
    def test_no_aws_config_raises_without_calling_bedrock(self, get_client):
        with self.assertRaises(embeddings.SemanticSearchError):
            embeddings.embed_text("warm coat")
        get_client.assert_not_called()


@override_settings(**AWS_SETTINGS, SEMANTIC_SEARCH_MIN_SCORE=0.25)
class SemanticSearchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.puffer = make_product("Puffer Vest")
        self.linen = make_product("Linen Shirt")
        self.blazer = make_product("Wool Blazer")
        store_embedding(self.puffer, WARM)
        store_embedding(self.linen, SUMMER)
        store_embedding(self.blazer, [0.6, 0.0, 0.8])

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_closest_product_comes_first_and_weak_matches_are_dropped(self, _embed):
        results = embeddings.semantic_search("something warm for a rainy commute")
        self.assertEqual(results, [self.puffer, self.blazer])

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_query_embedding_is_cached(self, embed):
        embeddings.semantic_search("Warm coat")
        embeddings.semantic_search("warm coat")
        embed.assert_called_once()

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_embeddings_from_another_model_are_ignored(self, _embed):
        ProductEmbedding.objects.update(model_id="old-model")
        with self.assertRaises(embeddings.SemanticSearchError):
            embeddings.semantic_search("warm coat")

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_no_embeddings_raises(self, _embed):
        ProductEmbedding.objects.all().delete()
        with self.assertRaises(embeddings.SemanticSearchError):
            embeddings.semantic_search("warm coat")


@override_settings(**AWS_SETTINGS, SEMANTIC_SEARCH_MIN_SCORE=0.25)
class SmartSearchViewTests(TestCase):
    def setUp(self):
        cache.clear()
        # The rainy-commute products don't contain the query words, so only smart search finds them.
        self.trench = make_product("Trench Coat", "Water resistant cotton.", colour="Camel")
        self.puffer = make_product("Puffer Vest", "Light quilted layer.", colour="Black")
        self.linen = make_product("Linen Shirt", "Breathable summer shirt for something light.")
        store_embedding(self.trench, WARM)
        store_embedding(self.puffer, [0.8, 0.6, 0.0])
        store_embedding(self.linen, SUMMER)
        self.url = reverse("products:product_list")

    def names(self, response) -> list[str]:
        return [p.name for p in response.context["products"]]

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_smart_mode_returns_products_by_meaning(self, _embed):
        response = self.client.get(self.url, {"q": "something warm for a rainy commute", "mode": "smart"})
        self.assertEqual(self.names(response), ["Trench Coat", "Puffer Vest"])
        self.assertFalse(response.context["smart_search_failed"])
        self.assertContains(response, 'value="smart" id="smart-search" checked')

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_filters_still_apply_to_smart_results(self, _embed):
        response = self.client.get(self.url, {"q": "warm", "mode": "smart", "color": "Black"})
        self.assertEqual(self.names(response), ["Puffer Vest"])

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_out_of_stock_products_are_hidden(self, _embed):
        self.trench.variants.update(stock_qty=0)
        response = self.client.get(self.url, {"q": "warm", "mode": "smart"})
        self.assertEqual(self.names(response), ["Puffer Vest"])

    @patch("products.embeddings.get_bedrock_runtime_client")
    def test_bedrock_error_falls_back_to_keyword_search(self, get_client):
        get_client.return_value.invoke_model.side_effect = client_error()
        with self.assertLogs("products.views", level="WARNING"):
            response = self.client.get(self.url, {"q": "something light", "mode": "smart"})
        # Keyword search matches "something"/"light" in the descriptions instead.
        self.assertCountEqual(self.names(response), ["Puffer Vest", "Linen Shirt"])
        self.assertTrue(response.context["smart_search_failed"])
        self.assertContains(response, "Smart search isn't available right now")

    @patch("products.embeddings.embed_text")
    def test_keyword_search_is_the_default(self, embed):
        response = self.client.get(self.url, {"q": "trench"})
        self.assertEqual(self.names(response), ["Trench Coat"])
        embed.assert_not_called()


@override_settings(**AWS_SETTINGS)
class BuildEmbeddingsCommandTests(TestCase):
    def setUp(self):
        self.trench = make_product("Trench Coat", "Water resistant cotton.")
        self.puffer = make_product("Puffer Vest", "Light quilted layer.")

    def run_command(self, *args: str) -> str:
        out = io.StringIO()
        call_command("build_embeddings", *args, stdout=out)
        return out.getvalue()

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_first_run_creates_then_second_run_skips_unchanged(self, embed):
        self.assertIn("2 created, 0 updated, 0 skipped", self.run_command())
        self.assertEqual(ProductEmbedding.objects.get(product=self.trench).vector, WARM)

        embed.reset_mock()
        self.assertIn("0 created, 0 updated, 2 skipped", self.run_command())
        embed.assert_not_called()

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_changed_text_or_model_is_re_embedded(self, _embed):
        self.run_command()
        self.trench.description = "Now fully waterproof."
        self.trench.save()
        self.assertIn("0 created, 1 updated, 1 skipped", self.run_command())

        with self.settings(BEDROCK_EMBEDDING_MODEL_ID="new-model"):
            self.assertIn("0 created, 2 updated, 0 skipped", self.run_command())
        self.assertEqual(ProductEmbedding.objects.get(product=self.puffer).model_id, "new-model")

    @patch("products.embeddings.embed_text", return_value=WARM)
    def test_force_re_embeds_everything(self, _embed):
        self.run_command()
        self.assertIn("0 created, 2 updated, 0 skipped", self.run_command("--force"))

    @patch("products.embeddings.embed_text", side_effect=embeddings.SemanticSearchError("no access"))
    def test_bedrock_failure_stops_with_clear_error(self, _embed):
        with self.assertRaisesMessage(CommandError, "no access"):
            self.run_command()


@override_settings(**AWS_SETTINGS)
class SimilarProductsTests(TestCase):
    def setUp(self):
        self.trench = make_product("Trench Coat")
        self.puffer = make_product("Puffer Vest")
        self.blazer = make_product("Wool Blazer")
        self.linen = make_product("Linen Shirt")
        store_embedding(self.trench, WARM)
        store_embedding(self.puffer, [0.8, 0.6, 0.0])
        store_embedding(self.blazer, [0.6, 0.0, 0.8])
        store_embedding(self.linen, SUMMER)

    @patch("products.embeddings.embed_text")
    def test_closest_product_comes_first_without_calling_bedrock(self, embed):
        results = embeddings.similar_products(self.trench)
        self.assertEqual(results, [self.puffer, self.blazer, self.linen])
        embed.assert_not_called()

    def test_product_itself_is_never_shown(self):
        self.assertNotIn(self.trench, embeddings.similar_products(self.trench))

    def test_limit_is_respected(self):
        self.assertEqual(embeddings.similar_products(self.trench, limit=1), [self.puffer])

    def test_out_of_stock_products_are_skipped(self):
        self.puffer.variants.update(stock_qty=0)
        self.assertEqual(embeddings.similar_products(self.trench), [self.blazer, self.linen])

    def test_embeddings_from_another_model_are_ignored(self):
        ProductEmbedding.objects.filter(product=self.puffer).update(model_id="old-model")
        self.assertNotIn(self.puffer, embeddings.similar_products(self.trench))

    def test_product_without_embedding_gives_empty_list(self):
        ProductEmbedding.objects.filter(product=self.trench).delete()
        self.assertEqual(embeddings.similar_products(self.trench), [])


@override_settings(**AWS_SETTINGS)
class ProductDetailSimilarProductsTests(TestCase):
    def setUp(self):
        self.trench = make_product("Trench Coat")
        self.puffer = make_product("Puffer Vest")
        store_embedding(self.trench, WARM)
        store_embedding(self.puffer, [0.8, 0.6, 0.0])

    def get_detail(self, product: Product):
        return self.client.get(reverse("products:product_detail", kwargs={"slug": product.slug}))

    @patch("products.embeddings.embed_text")
    def test_page_shows_similar_products(self, embed):
        response = self.get_detail(self.trench)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["similar_products"], [self.puffer])
        self.assertContains(response, "You might also like")
        embed.assert_not_called()

    def test_section_hidden_when_product_has_no_embedding(self):
        ProductEmbedding.objects.filter(product=self.trench).delete()
        response = self.get_detail(self.trench)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["similar_products"], [])
        self.assertNotContains(response, "You might also like")

    @patch("products.views.similar_products", side_effect=RuntimeError("bad vector"))
    def test_unexpected_error_still_renders_page(self, _similar):
        with self.assertLogs("products.views", level="ERROR"):
            response = self.get_detail(self.trench)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "You might also like")


def load_placeholder_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "create_product_placeholders.py"
    spec = importlib.util.spec_from_file_location("create_product_placeholders", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PlaceholderScriptTests(TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp)
        self.csv_path = self.tmp / "images.csv"
        self.csv_path.write_text(
            "image_id,product_id,variant_id,image_url,alt_text,sort_order\n"
            "1,101,,/static/images/products/real-photo_1.jpg,Real Photo image 1,1\n"
            "2,101,,/static/images/products/missing-photo_1.jpg,Missing Photo image 1,2\n",
            encoding="utf-8",
        )
        self.out_dir = self.tmp / "products"
        self.out_dir.mkdir()
        self.real_photo = self.out_dir / "real-photo_1.jpg"
        self.real_photo.write_bytes(b"real photo bytes")

    def test_existing_images_are_kept_and_only_missing_ones_created(self):
        script = load_placeholder_script()
        with patch.object(script, "SEED_CSV", self.csv_path), patch.object(script, "OUT_DIR", self.out_dir), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            script.main()

        self.assertEqual(self.real_photo.read_bytes(), b"real photo bytes")
        self.assertTrue((self.out_dir / "missing-photo_1.jpg").exists())
        self.assertIn("Created 1 placeholder image(s), skipped 1 existing", out.getvalue())


def converse_reply(text: str) -> dict:
    return {"output": {"message": {"role": "assistant", "content": [{"text": text}]}}}


@override_settings(BEDROCK_TEXT_MODEL_ID="amazon.nova-micro-v1:0")
class GenerateDescriptionTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        user_model = get_user_model()
        self.staff = user_model.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.customer = user_model.objects.create_user("shopper", "shopper@example.com", "pass12345")
        self.product = make_product("Trench Coat", "Old description.", colour="Camel")
        self.url = reverse("admin:products_product_generate_description", args=[self.product.pk])
        patcher = patch("products.descriptions.get_bedrock_runtime_client")
        self.client_factory = patcher.start()
        self.addCleanup(patcher.stop)
        self.bedrock = self.client_factory.return_value

    def test_prompt_lists_facts_and_leaves_out_blank_material(self):
        from products.descriptions import build_description_prompt

        prompt = build_description_prompt(self.product)

        self.assertIn("Name: Trench Coat", prompt)
        self.assertIn("Brand: Northfield", prompt)
        self.assertIn("Colours: Camel", prompt)
        self.assertIn("Sizes: M", prompt)
        self.assertNotIn("Material:", prompt)
        self.assertNotIn("49.00", prompt)

    def test_staff_user_sees_the_draft_and_nothing_is_saved_yet(self):
        self.bedrock.converse.return_value = converse_reply("A smart camel trench coat.")
        self.client.force_login(self.staff)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "A smart camel trench coat.")
        self.assertContains(response, "Old description.")
        call = self.bedrock.converse.call_args.kwargs
        self.assertEqual(call["modelId"], "amazon.nova-micro-v1:0")
        self.assertIn("Trench Coat", call["messages"][0]["content"][0]["text"])
        self.product.refresh_from_db()
        self.assertEqual(self.product.description, "Old description.")

    def test_non_staff_user_is_sent_to_login(self):
        self.client.force_login(self.customer)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("admin:login"), response["Location"])
        self.bedrock.converse.assert_not_called()

    def test_use_this_saves_the_edited_text(self):
        self.client.force_login(self.staff)

        response = self.client.post(self.url, {"description": "  Edited draft text.  "})

        self.assertRedirects(response, reverse("admin:products_product_change", args=[self.product.pk]))
        self.product.refresh_from_db()
        self.assertEqual(self.product.description, "Edited draft text.")
        self.bedrock.converse.assert_not_called()

    def test_empty_post_saves_nothing(self):
        self.client.force_login(self.staff)

        self.client.post(self.url, {"description": "   "})

        self.product.refresh_from_db()
        self.assertEqual(self.product.description, "Old description.")

    def test_bedrock_error_shows_message_and_saves_nothing(self):
        self.bedrock.converse.side_effect = client_error()
        self.client.force_login(self.staff)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Amazon Bedrock could not write a draft (ClientError).")
        self.assertNotContains(response, 'value="Use this"')
        self.product.refresh_from_db()
        self.assertEqual(self.product.description, "Old description.")

    def test_change_form_links_to_generate_page(self):
        self.client.force_login(self.staff)

        response = self.client.get(reverse("admin:products_product_change", args=[self.product.pk]))

        self.assertContains(response, self.url)
