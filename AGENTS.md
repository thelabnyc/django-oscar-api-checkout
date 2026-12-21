# AGENTS.md

`django-oscar-api-checkout` extends `django-oscar-api` with a checkout API and pluggable payment method interface.

## Development Commands

Run backend commands inside Docker via `docker compose` (tests and migrations require PostgreSQL):

```bash
# Run tests
docker compose run --rm test uv run python manage.py test oscarapicheckout -v 2 --buffer --noinput

# Run full tox matrix (see tox.ini for env names)
docker compose run --rm test uv run tox

# Type checking (mypy config in pyproject.toml)
docker compose run --rm test uv run mypy oscarapicheckout sandbox

# Format with ruff
docker compose run --rm test uv run ruff format .

# Migrations
docker compose run --rm test uv run python manage.py makemigrations
docker compose run --rm test uv run python manage.py migrate
```

Run pre-commit hooks on the host (`make test_precommit` or `prek run --all-files`).

## Architecture

### Core Payment Flow

1. **Order Creation** (`views.CheckoutView.post`): validates via `CheckoutSerializer`, freezes the basket, creates an order with status `ORDER_STATUS_PENDING`, records payment methods in session, and returns order + payment states.
2. **Payment State Management** (`utils.py`): payment states are pickled in session under `CHECKOUT_PAYMENT_STEPS`. Status flow: `PENDING` → `COMPLETE` / `DECLINED` → `CONSUMED`.
3. **Order Status Transitions** (`utils._update_order_status`):
   - All payments `COMPLETE` → order becomes `AUTHORIZED`, payments marked `CONSUMED`.
   - Any payment `DECLINED` → order becomes `PAYMENT_DECLINED`.
   - Declined orders keep the same order number, thaw and restore the basket to session, and reset lines/discounts/vouchers. Retry via `utils.OrderUpdater.update_order()` rather than creating a new order.
4. **Payment Method Plugins** (`methods.py`): subclass `PaymentMethod[T: PaymentMethodData]`, set `name` and `code`, implement `_record_payment()` returning a `PaymentStatus` (`Complete`, `Declined`, `Deferred`, `FormPostRequired`), manage payment `Source` via `get_source()`, and record events with `make_authorize_event()` / `make_debit_event()`. Built-in methods: `Cash`, `PayLater`.

### Key Components

- **Serializers** (`serializers.py`): `CheckoutSerializer`, `PaymentMethodsSerializer` (built dynamically from `settings.API_ENABLED_PAYMENT_METHODS`), `DiscriminatedUnionSerializer` (polymorphic payment method payloads), `SignedTokenRelatedField` (server-signed basket/order tokens).
- **Views** (`views.py`): `PaymentMethodsView`, `CheckoutView`, `PaymentStatesView`, `CompleteDeferredPaymentView`.
- **States** (`states.py`): `Complete`, `Declined`, `Deferred`, `Consumed`, `FormPostRequired`.
- **Permissions** (`permissions.py`): `Public`, `StaffOnly`, `CustomerOnly`.
- **Fraud Detection** (`fraud.py`): pluggable `FraudRule` rules via `settings.API_CHECKOUT_FRAUD_CHECKS` (built-in: `AddressVelocity`).
- **Sandbox & Tests**: `sandbox/` holds the test Django project (`sandbox/settings.py`, `sandbox.order.models`, `sandbox/creditcards/`). Tests subclass `oscarapicheckout.tests.base.BaseTest`.
