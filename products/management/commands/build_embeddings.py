from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from products import embeddings
from products.models import Product, ProductEmbedding


class Command(BaseCommand):
    help = "Create or refresh product embeddings for semantic search (only changed products unless --force)"

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Re-embed every product")

    def handle(self, *args, **options):
        force: bool = options["force"]
        model_id = settings.BEDROCK_EMBEDDING_MODEL_ID
        created = updated = skipped = 0

        products = Product.objects.select_related("brand", "category", "embedding").prefetch_related("variants")
        for product in products:
            text = embeddings.build_product_text(product)
            new_hash = embeddings.text_hash(text)
            existing = getattr(product, "embedding", None)

            if existing and not force and existing.text_hash == new_hash and existing.model_id == model_id:
                skipped += 1
                continue

            try:
                vector = embeddings.embed_text(text)
            except embeddings.SemanticSearchError as exc:
                raise CommandError(
                    f"Stopped at '{product.name}': {exc}. "
                    f"So far: {created} created, {updated} updated, {skipped} skipped."
                ) from exc

            ProductEmbedding.objects.update_or_create(
                product=product,
                defaults={"vector": vector, "text_hash": new_hash, "model_id": model_id},
            )
            if existing:
                updated += 1
            else:
                created += 1

        self.stdout.write(self.style.SUCCESS(
            f"Embeddings: {created} created, {updated} updated, {skipped} skipped."
        ))
