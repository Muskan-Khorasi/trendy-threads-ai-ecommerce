# Trendy Threads Ecommerce Site

[![Tests](https://github.com/Muskan-Khorasi/trendy-threads-ai-ecommerce/actions/workflows/tests.yml/badge.svg)](https://github.com/Muskan-Khorasi/trendy-threads-ai-ecommerce/actions/workflows/tests.yml)

A complete Django-based fashion ecommerce site with Stripe payments and AWS Bedrock RAG chatbot support.

## Tech Stack

- **Backend:** Django 5.x, Python 3.x
- **Database:** SQLite (development), PostgreSQL recommended for production
- **Payments:** Stripe (test mode)
- **AI/RAG:** AWS Bedrock Knowledge Base (Claude)
- **Frontend:** HTML, CSS, JavaScript (Bootstrap 5, HTMX)
- **Dependencies:** django-environ, stripe, boto3, Pillow, pandas

## Features

- **Product Management**: Products with variants (size/color combinations), brands, categories
- **Shopping Cart**: Session-based cart with variant selection
- **Stripe Payments**: Checkout via Stripe Checkout (redirect to Stripe’s page for card, Apple Pay, Google Pay; orders via webhook)
- **AWS Bedrock RAG Chatbot**: Support chatbot using AWS Bedrock Knowledge Base
- **Smart search**: Search the shop by meaning (Amazon Titan embeddings), with keyword search as the fallback
- **Modern UI**: Clean, responsive design optimized for fashion ecommerce

## Code Organization Map

```
trendy-threads/
├── config/           # Django settings, URLs
├── accounts/         # Auth, profile, addresses
├── products/         # Catalog, search, wishlist
├── cart/             # Session cart, line items
├── orders/           # Checkout, Stripe, webhook
├── chatbot/          # Bedrock RAG service and API
├── templates/        # HTML (base, products, cart, orders, chatbot)
├── static/           # CSS, JS, images
├── data/             # Seed data
└── .env.example      # Environment template
```

- **Views:** Request handling and orchestration
- **Models:** Data layer and business objects
- **Services:** `chatbot/services.py` — Bedrock RAG logic
- **Forms:** `accounts/forms.py` — user and address forms
- **Context processors:** Cart and nav data for templates

## Quick Start

### 1. Setup Environment

```bash
# Create virtual environment
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env` and fill in your values:

```bash
cp .env.example .env
```

Required variables:

- `SECRET_KEY` – Django secret key  
- `STRIPE_PUBLISHABLE_KEY`, `STRIPE_SECRET_KEY` – from [Stripe Dashboard](https://dashboard.stripe.com/apikeys)  
- `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `BEDROCK_KNOWLEDGE_BASE_ID` – for the RAG chatbot

Never commit `.env`. It is listed in `.gitignore`.

### 3. Setup Database

```bash
# Run migrations
python manage.py migrate

# Create superuser
python manage.py createsuperuser

# Import product data from CSV files
python manage.py import_ecommerce_data

# Optional: build embeddings for smart search (needs AWS, see below)
python manage.py build_embeddings
```

`build_embeddings` only re-embeds products whose text or embedding model changed. Use `--force` to re-embed everything.

The import command looks for CSV files in `data/seed_data/` (within the project) by default. The seed data is included in the project for easy setup.

To use a different directory:

```bash
python manage.py import_ecommerce_data --data-dir /path/to/csv/files
```

Use `--clear` to clear existing data before importing:

```bash
python manage.py import_ecommerce_data --clear
```

### 4. Run Server

```bash
python manage.py runserver
```

Visit http://127.0.0.1:8000

## Project Structure

- `config/` - Django settings and URL configuration
- `products/` - Product models, views, admin, CSV import command
- `cart/` - Session-based shopping cart
- `orders/` - Order models, Stripe checkout integration
- `chatbot/` - AWS Bedrock RAG chatbot service
- `templates/` - HTML templates
- `static/` - Static files (CSS, JS, images)

## Database Models

- **Brand**: Brand name and country
- **Category**: Hierarchical categories (supports parent categories)
- **Product**: Product information with brand and category relationships
- **ProductVariant**: Size/color combinations with individual prices and stock
- **ProductImage**: Multiple images per product/variant
- **Order**: Order information with Stripe payment details
- **OrderItem**: Order line items with variant information

## Stripe Setup

1. Get test keys from [Stripe Dashboard](https://dashboard.stripe.com/apikeys) (Test mode)
2. Add `STRIPE_PUBLISHABLE_KEY` (pk_test_...) and `STRIPE_SECRET_KEY` (sk_test_...) to `.env`
3. **Webhooks (required for Stripe Checkout):** So orders are created even if the customer closes the tab after paying, add `STRIPE_WEBHOOK_SECRET` to `.env`
4. **Optional:** `DOMAIN` – base URL for success/cancel redirects (default: `http://localhost:8000`)

**Payment flow (Stripe Checkout only, ideal for demos):** Click "Pay with Stripe Checkout" → redirect to Stripe’s hosted page (card, Apple Pay, Google Pay) → order created via webhook. Works even if the user closes the tab after paying.

**Local testing (with webhook):**
```bash
# Terminal 1: Run Django
python manage.py runserver

# Terminal 2: Forward webhooks (install Stripe CLI first)
stripe listen --forward-to localhost:8000/orders/webhook/
```
Copy the `whsec_...` signing secret from the Stripe CLI output into `.env` as `STRIPE_WEBHOOK_SECRET`.

**Test Cards:**
- Success: `4242 4242 4242 4242`
- Declined: `4000 0000 0000 0002`
- Use any future expiry, any 3-digit CVC, any ZIP

### Step-by-step: Dummy test (local)

**Prerequisites:** `.env` has `STRIPE_PUBLISHABLE_KEY` and `STRIPE_SECRET_KEY` (test keys). For webhook tests, you need Stripe CLI and `STRIPE_WEBHOOK_SECRET` in `.env`.

1. **Start the app**
   ```bash
   cd trendy-threads
   python manage.py runserver
   ```
   Leave this running.

2. **Add something to the cart**
   - Open http://127.0.0.1:8000/
   - Go to Shop, add a product to cart, then open http://127.0.0.1:8000/orders/checkout/

3. **Test Stripe Checkout (redirect flow)**
   - On the checkout page, click **"Pay $X with Stripe Checkout"** (purple button).
   - You are redirected to Stripe’s page. Use:
     - Card: `4242 4242 4242 4242`
     - Expiry: any future date (e.g. 12/34)
     - CVC: any 3 digits (e.g. 123)
     - ZIP: any (e.g. 12345)
   - Complete payment. You should land on `/orders/success/` with “Payment successful”.
   - In Django admin (http://127.0.0.1:8000/admin/orders/order/) confirm a new order with status “Paid” and `paid_at` set.

4. **Test webhook (order created even if tab is closed)** (optional)
   - In a **second terminal**: `stripe listen --forward-to localhost:8000/orders/webhook/`. Copy the `whsec_...` secret to `.env` as `STRIPE_WEBHOOK_SECRET`, then restart `runserver`.
   - Add to cart, go to checkout, click **"Pay with Stripe Checkout"**, complete payment on Stripe, then **close the success tab** before the redirect finishes.
   - In admin, the order should still appear via the `checkout.session.completed` webhook.

5. **Test cancel**
   - Checkout → “Pay with Stripe Checkout” → on Stripe’s page click **Back** (or cancel). You should land on `/orders/cancel/` and no order should be created.

6. **Test declined card (optional)**
   - Use card `4000 0000 0000 0002`. Payment should be declined; no order in admin.

## AWS Bedrock RAG Chatbot Setup

1. Create an IAM user for the app and attach the least-privilege policy from [IAM permissions](#iam-permissions) below (not `AmazonBedrockFullAccess` or `AmazonS3FullAccess`)
2. Create S3 bucket and upload knowledge base files from `Database/academic_ecommerce_rag_pack_txt/knowledge_base/`
3. Create Bedrock Knowledge Base:
   - Data source: Your S3 bucket
   - Use default embeddings and "Quick create" vector store
   - Sync and wait until Ready
4. Copy Knowledge Base ID to `BEDROCK_KNOWLEDGE_BASE_ID` in `.env`
5. Add AWS credentials (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`) to `.env`
6. For smart search, enable access to **Amazon Titan Text Embeddings V2** in the Bedrock console, then run `python manage.py build_embeddings`

### IAM permissions

The app's IAM user only needs the actions below. Replace `<region>`, `<account-id>`, `<kb-id>` and `<bucket>` with your own values.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ChatbotRetrieveAndGenerate",
      "Effect": "Allow",
      "Action": "bedrock:RetrieveAndGenerate",
      "Resource": "*"
    },
    {
      "Sid": "ChatbotKnowledgeBase",
      "Effect": "Allow",
      "Action": "bedrock:Retrieve",
      "Resource": "arn:aws:bedrock:<region>:<account-id>:knowledge-base/<kb-id>"
    },
    {
      "Sid": "InvokeModels",
      "Effect": "Allow",
      "Action": "bedrock:InvokeModel",
      "Resource": [
        "arn:aws:bedrock:<region>::foundation-model/amazon.nova-micro-v1:0",
        "arn:aws:bedrock:<region>::foundation-model/amazon.titan-embed-text-v2:0"
      ]
    },
    {
      "Sid": "UploadKnowledgeBaseFiles",
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": "arn:aws:s3:::<bucket>/knowledge_base/*"
    }
  ]
}
```

Notes:

- `bedrock:RetrieveAndGenerate` does not support resource-level permissions, so it must use `"*"`. Access to your data is still limited by `bedrock:Retrieve` on the one knowledge base.
- `bedrock:InvokeModel` also covers the Converse API (there is no separate `bedrock:Converse` action).
- If `BEDROCK_MODEL_ARN` or `BEDROCK_TEXT_MODEL_ID` points to a cross-region inference profile (for example `us.amazon.nova-micro-v1:0`), also allow `arn:aws:bedrock:<region>:<account-id>:inference-profile/us.amazon.nova-micro-v1:0` and the Nova Micro foundation-model ARN in every region the profile routes to.
- The `UploadKnowledgeBaseFiles` statement is only for `scripts/upload_knowledge_base_to_s3.py`. Remove it once the files are uploaded. The app never reads S3 at runtime.
- Creating the S3 bucket and the knowledge base is a one-off console job for an admin account, not for this user.

| Feature | Action | Resource |
|---|---|---|
| Chatbot (RAG) | `bedrock:RetrieveAndGenerate`, `bedrock:Retrieve`, `bedrock:InvokeModel` | `*` (RetrieveAndGenerate has no resource type), `arn:aws:bedrock:<region>:<account-id>:knowledge-base/<kb-id>`, `arn:aws:bedrock:<region>::foundation-model/amazon.nova-micro-v1:0` |
| Knowledge base upload script | `s3:PutObject` | `arn:aws:s3:::<bucket>/knowledge_base/*` |
| Smart search (embeddings) | `bedrock:InvokeModel` | `arn:aws:bedrock:<region>::foundation-model/amazon.titan-embed-text-v2:0` |
| Admin description drafts (Converse API) | `bedrock:InvokeModel` | `arn:aws:bedrock:<region>::foundation-model/amazon.nova-micro-v1:0` (plus the inference profile ARN if `BEDROCK_TEXT_MODEL_ID` is set to `us.amazon.nova-micro-v1:0`) |
| Chatbot eval judge (`eval_chatbot --judge`) | `bedrock:InvokeModel` | `arn:aws:bedrock:<region>::foundation-model/amazon.nova-micro-v1:0` (if you use the `us.amazon.nova-micro-v1:0` inference profile, also its ARN `arn:aws:bedrock:<region>:<account-id>:inference-profile/us.amazon.nova-micro-v1:0`) |

## How semantic search works

Each product's name, brand, category, description, materials, care notes, colours and sizes are joined into a short text and turned into a 512-number vector with Amazon Titan Text Embeddings V2. `build_embeddings` stores these vectors in the `ProductEmbedding` table. When a shopper ticks **Smart search**, the query is embedded the same way (cached for 24 hours), compared with every product vector by cosine similarity, and products above `SEMANTIC_SEARCH_MIN_SCORE` are shown best match first. The usual size, colour, brand, price and category filters still apply on top. If Bedrock is unavailable or no embeddings exist yet, the shop logs a warning and falls back to keyword search with a short notice. With a small catalogue a JSON field and a plain loop are enough; at larger scale the next step would be a vector index such as pgvector or Amazon OpenSearch.

## Chatbot evaluation

`data/eval/chatbot_eval.jsonl` holds 30 questions written from the knowledge base files: 25 the policy docs can answer and 5 they can't (such as "What's my order number?"). Each answerable question lists short phrases the answer must contain and the file it should cite.

```bash
python manage.py eval_chatbot --label baseline
python manage.py eval_chatbot --label baseline --judge   # also let Nova Micro grade each answer
```

Each answer is scored on:

- **facts**: every required phrase is in the answer (case and dash style ignored) and no forbidden phrase is
- **source**: the expected file is among the cited sources
- **refusal** (unanswerable questions): the reply points to the support team and doesn't make up an answer

The command prints a table and totals and saves a JSON report to `data/eval/results/<date>-<label>.json`, including the model, `CHATBOT_KB_NUMBER_OF_RESULTS` and a hash of the prompt, so runs can be compared. Change one thing at a time and rerun.

| Change | Facts | Source | Refusal |
|---|---|---|---|
| Baseline (Nova Micro, 5 results) | – | – | – |

## Admin Interface

Access admin at http://127.0.0.1:8000/admin/

Manage:
- Brands
- Categories (hierarchical)
- Products (with inline variants and images)
- Orders

## CSV Import

The `import_ecommerce_data` command imports data from `data/seed_data/`:
- `brands.csv` → Brand model (2 brands)
- `categories.csv` → Category model (3 categories with hierarchical support)
- `products.csv` → Product model (15 products)
- `product_variants.csv` → ProductVariant model (~193 variants with individual prices/stock)
- `product_images_placeholder.csv` → ProductImage model (~32 images)

See `data/README.md` for detailed information about the seed data structure.

## Key URLs

- Home: http://127.0.0.1:8000/
- Shop: http://127.0.0.1:8000/products/
- Cart: http://127.0.0.1:8000/cart/
- Checkout: http://127.0.0.1:8000/orders/checkout/
- Admin: http://127.0.0.1:8000/admin/

## Stripe Checkout – Local Verification Checklist

1. [ ] Add items to cart and go to `/orders/checkout/`
2. [ ] Click **"Pay $X with Stripe Checkout"** (purple button)
3. [ ] Browser redirects to Stripe; enter card `4242 4242 4242 4242`, any future expiry, any CVC
4. [ ] Complete payment → redirected to `/orders/success/`; see "Payment successful" and order total
5. [ ] In Django admin (`/admin/orders/order/`), confirm order exists with `status=Paid` and `paid_at` set
6. [ ] **Webhook test (user closed tab):** Start `stripe listen --forward-to localhost:8000/orders/webhook/`, pay again, close the Stripe success tab before it redirects. Order should still appear in admin via webhook.
7. [ ] Test cancel: click "Pay with Stripe Checkout", then click "Back" on Stripe → lands on `/orders/cancel/`

## Production Checklist

- [ ] Set `DEBUG=False` and strong `SECRET_KEY`
- [ ] Set `ALLOWED_HOSTS` to your domain
- [ ] Use Stripe **live** keys and HTTPS
- [ ] Serve over HTTPS
- [ ] Keep `.env` secure (use secrets manager in production)
- [ ] Run `python manage.py collectstatic` for static files
- [ ] Consider PostgreSQL instead of SQLite for production

## Running Tests

```bash
python manage.py test accounts cart orders chatbot products config
```

To see test coverage, install the dev requirements and run the suite under `coverage`:

```bash
pip install -r requirements-dev.txt
coverage run manage.py test accounts cart orders chatbot products config
coverage report
```

CI runs the same commands and prints the coverage summary in the job log.

Tests cover authentication flows (including open redirect prevention), cart validation, checkout redirects, and chatbot input handling.

## Security Considerations

- **Secrets:** All API keys and secrets are read from environment variables via `.env` (never committed).
- **CSRF:** Enabled on all state-changing endpoints; Stripe webhook uses signature verification instead.
- **Headers:** X-Frame-Options, X-Content-Type-Options, and X-XSS-Protection are set.
- **Input validation:** Cart quantities, payment IDs, and chatbot input are validated server-side.
- **Open redirects:** Login `next` parameter is validated before redirect.

## Privacy

- Personal data is collected only when necessary (registration, checkout).
- Passwords are hashed; no raw credentials are logged.
- Payment details are handled by Stripe; card data never touches the server.
- Chatbot queries are sent to AWS Bedrock; no persistent storage of chat content.

## License

This project is for educational purposes.
