import logging
from typing import TYPE_CHECKING, Any

import stripe
import swapper
from constance import config
from django.apps import apps
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework import viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from baseapp_core.rest_framework.decorators import action
from baseapp_core.rest_framework.mixins import DestroyModelMixin

from .models import card_holds_enabled
from .permissions import (
    DRFCustomerPermissions,
    DRFPurchasePermissions,
    DRFSubscriptionPermissions,
    is_entity_owner,
)
from .serializers import (
    EntityIdSerializer,
    PurchaseCreateSerializer,
    PurchaseSerializer,
    StripeCustomerSerializer,
    StripeInvoiceSerializer,
    StripePaymentMethodSerializer,
    StripeProductSerializer,
    StripeSubscriptionSerializer,
    StripeWebhookSerializer,
)
from .utils import (
    STRIPE_SUBSCRIPTION_LIST_STATUSES,
    StripeService,
    StripeWebhookHandler,
    entity_pk_from_id,
    stripe_dict,
)

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet
    from django.http import JsonResponse

    from .models import BaseCustomer

logger = logging.getLogger(__name__)


def _query_flag(request: Request, name: str) -> bool:
    """Query params arrive as strings, so `?flag=false` would otherwise be truthy."""
    value = request.query_params.get(name)
    if value is None:
        return False
    return value.strip().lower() in ("1", "true", "yes", "on")


Customer = swapper.load_model("baseapp_payments", "Customer")
Subscription = swapper.load_model("baseapp_payments", "Subscription")


class StripeSubscriptionViewset(
    viewsets.GenericViewSet,
    viewsets.mixins.RetrieveModelMixin,
    viewsets.mixins.ListModelMixin,
    viewsets.mixins.CreateModelMixin,
    viewsets.mixins.UpdateModelMixin,
    DestroyModelMixin,
):
    serializer_class = StripeSubscriptionSerializer
    queryset = Subscription.objects.all()
    permission_classes = [IsAuthenticated, DRFSubscriptionPermissions]
    lookup_field = "remote_subscription_id"

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = self.get_object()
        subscription = StripeService().retrieve_subscription(
            instance.remote_subscription_id,
            expand=["latest_invoice.confirmation_secret", "items.data.price.product"],
        )
        serializer = self.get_serializer(subscription)
        return Response(serializer.data, status=200)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # CreateModelMixin never calls has_object_permission - there is no object yet -
        # so without this the only gate is IsAuthenticated and any entity_id would be
        # accepted, billing that entity's saved card.
        params = EntityIdSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        customer = self._customer_from_entity_id(params.validated_data["entity_id"])
        self.check_object_permissions(request, customer)
        return super().create(request, *args, **kwargs)

    def _customer_from_entity_id(self, entity_id: "str | int | None") -> "BaseCustomer":
        if not entity_id:
            raise ValidationError({"entity_id": [_("This field is required.")]})
        entity_id = entity_pk_from_id(entity_id)
        if not entity_id:
            raise NotFound(_("Customer not found"))
        customer = Customer.objects.filter(entity_id=entity_id).first()
        if not customer:
            raise NotFound(_("Customer not found"))
        return customer

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        entity_id = request.query_params.get("entity_id")
        if not entity_id:
            return Response({"error": "entity_id is required"}, status=400)
        # None for an unreadable id; querying on "" would raise ValueError from the pk field.
        entity_id = entity_pk_from_id(entity_id)
        customer = (
            Customer.objects.filter(entity_id=entity_id).first() if entity_id is not None else None
        )
        if not customer:
            return Response({"error": "Customer not found"}, status=404)
        # No get_object() on this route, so the entity has to be authorized explicitly.
        self.check_object_permissions(request, customer)

        # Stripe returns every non-canceled subscription unless asked otherwise. The
        # default here is the narrower "active", with `?status=` to widen it - `all`
        # included, which Stripe understands as "canceled ones too".
        status_filter = request.query_params.get("status") or "active"
        if status_filter not in STRIPE_SUBSCRIPTION_LIST_STATUSES:
            # Unvalidated, this reached Stripe, raised, and left the caller with a 500
            # for what is a malformed request.
            return Response(
                {"status": [f"'{status_filter}' is not a valid subscription status."]},
                status=400,
            )
        subscriptions = StripeService().list_subscriptions(
            customer.remote_customer_id, status=status_filter
        )
        serializer = self.get_serializer(subscriptions.auto_paging_iter(), many=True)
        return Response(serializer.data, status=200)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            subscription = self.get_object()
            StripeService().delete_subscription(subscription.remote_subscription_id)
            subscription.delete()
            return Response({}, status=204)
        except NotFound:
            return Response({"error": "Subscription not found"}, status=404)
        except PermissionDenied:
            return Response(
                {"error": "You are not allowed to delete this subscription"}, status=403
            )
        except Exception as e:
            logger.exception(e)
            return Response({"error": "Error deleting subscription"}, status=500)


class StripeWebhookViewset(viewsets.GenericViewSet):
    serializer_class = StripeWebhookSerializer
    permission_classes = []

    def create(self, request: Request) -> "JsonResponse":
        endpoint_secret = settings.STRIPE_WEBHOOK_SECRET
        response = StripeWebhookHandler().webhook_handler(request, endpoint_secret)
        return response


class StripeProductViewset(viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = StripeProductSerializer

    def get_queryset(self) -> "QuerySet[BaseCustomer]":
        return []

    def list(self, request: Request) -> Response:
        try:
            products = StripeService().list_products(expand=["data.default_price"])
            serializer = self.serializer_class(products, many=True)
            return Response(serializer.data, status=200)
        except Exception as e:
            logger.exception("Failed to retrieve products: %s", e)
            return Response({"error": "An internal error has occurred"}, status=500)

    def retrieve(self, request: Request, pk: "str | None" = None) -> Response:
        try:
            product = StripeService().retrieve_product(pk)
            if not product:
                return Response({"error": "Product not found"}, status=404)
            serializer = self.serializer_class(product)
            return Response(serializer.data, status=200)
        except Exception as e:
            logger.exception("Failed to retrieve product: %s", e)
            return Response({"error": "An internal error has occurred"}, status=500)


class StripeCustomerViewset(
    viewsets.GenericViewSet,
    viewsets.mixins.RetrieveModelMixin,
    viewsets.mixins.CreateModelMixin,
):
    serializer_class = StripeCustomerSerializer
    queryset = Customer.objects.all()
    permission_classes = [IsAuthenticated, DRFCustomerPermissions]
    lookup_field = "entity_id"

    def get_object(self) -> "BaseCustomer":
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        relay_id = self.kwargs[lookup_url_kwarg]
        if relay_id == "me":
            # STRIPE_CUSTOMER_ENTITY_MODEL is configurable. Hardcoding the profile
            # looked up a profile id as an entity_id of whatever the configured model
            # is, and 500'd outright for a user with no profile.
            entity_model = apps.get_model(config.STRIPE_CUSTOMER_ENTITY_MODEL)
            if isinstance(self.request.user, entity_model):
                entity_id = self.request.user.pk
            else:
                entity_id = getattr(self.request.user, "profile_id", None)
            if entity_id is None:
                raise NotFound(_("Customer not found"))
        else:
            if relay_id.isdigit() or not entity_pk_from_id(relay_id):
                # A raw pk (or anything that isn't a relay id): DRF resolves it and runs
                # the object permission check itself. Checked before decoding, because some
                # raw pks are also valid base64 and decode to a garbage pk.
                return super().get_object()
            entity_id = entity_pk_from_id(relay_id)
        try:
            obj = self.queryset.get(entity_id=entity_id)
        except (Customer.DoesNotExist, ValueError, TypeError):
            raise NotFound(_("Customer not found"))
        # Every path has to land here. Returning early from any branch above is what
        # let a relay id read another entity's cards - DRF only runs the object
        # permission check inside super().get_object().
        self.check_object_permissions(self.request, obj)
        return obj

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        # CreateModelMixin never calls has_object_permission - there is no object yet -
        # and what has to be checked is the entity being billed rather than a Customer,
        # which DRFCustomerPermissions has no branch for. Without this the only gate is
        # IsAuthenticated, so any entity_id had a Stripe customer created against it.
        # StripeSubscriptionViewset.create guards its own route the same way.
        params = EntityIdSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        entity = self._entity_from_entity_id(params.validated_data["entity_id"])
        if not is_entity_owner(entity, request.user):
            raise PermissionDenied()
        return super().create(request, *args, **kwargs)

    def _entity_from_entity_id(self, entity_id: "str | int | None") -> "Model":
        """Resolve the entity a create request would bill, or raise the matching error."""
        if not entity_id:
            # The serializer only sets `entity` when entity_id is truthy but create()
            # pops it unconditionally, so reaching it without one is a 500.
            raise ValidationError({"entity_id": [_("This field is required.")]})
        entity_id = entity_pk_from_id(entity_id)
        if not entity_id:
            raise NotFound(_("Entity not found"))
        entity_model = apps.get_model(config.STRIPE_CUSTOMER_ENTITY_MODEL)
        entity = entity_model.objects.filter(pk=entity_id).first()
        if not entity:
            raise NotFound(_("Entity not found"))
        return entity

    @action(
        methods=["GET"],
        detail=True,
        serializer_class=StripeInvoiceSerializer,
    )
    def invoices(
        self, request: Request, pk: "str | None" = None, *args: Any, **kwargs: Any
    ) -> Response:
        customer = self.get_object()
        # Materialized because paginate_queryset slices; the service hands back a
        # Stripe ListObject like every other list_* method.
        invoices = list(
            StripeService().list_invoices(customer.remote_customer_id).auto_paging_iter()
        )
        page = self.paginate_queryset(invoices)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(invoices, many=True)
        return Response(serializer.data, status=200)

    @action(
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        detail=True,
        serializer_class=StripePaymentMethodSerializer,
        url_path="payment-methods(?:/(?P<payment_method_id>[^/.]+))?",
    )
    def payment_methods(
        self,
        request: Request,
        pk: "str | None" = None,
        payment_method_id: "str | None" = None,
        *args: Any,
        **kwargs: Any,
    ) -> Response:
        customer = self.get_object()
        request._request.customer = customer
        payment_method_viewset = StripePaymentMethodViewset()
        payment_method_viewset.request = request
        payment_method_viewset.format_kwarg = getattr(self, "format_kwarg", None)
        if request.method == "GET":
            return payment_method_viewset.list(request)
        elif request.method == "POST":
            return payment_method_viewset.create(request)
        elif request.method in ["PUT", "PATCH"]:
            if not payment_method_id:
                return Response(
                    {"error": "payment_method_id is required in URL path for update operations"},
                    status=400,
                )
            return payment_method_viewset.update(request, pk=payment_method_id)
        elif request.method == "DELETE":
            if not payment_method_id:
                return Response(
                    {"error": "payment_method_id is required in URL path for delete operations"},
                    status=400,
                )
            return payment_method_viewset.delete(request, pk=payment_method_id)


class StripePaymentMethodViewset(viewsets.GenericViewSet):
    serializer_class = StripePaymentMethodSerializer

    def list(self, request: Request) -> Response:
        try:
            customer = getattr(request._request, "customer", None)
            if not customer:
                return Response({"error": "Customer information is required"}, status=400)
            payment_methods = StripeService().get_customer_payment_methods(
                customer.remote_customer_id
            )
            serializer = self.get_serializer(payment_methods, many=True)
            return Response(serializer.data, status=200)
        except Exception as e:
            logger.exception("Failed to retrieve payment methods: %s", e)
            return Response({"error": "An internal error has occurred"}, status=500)

    # This method is used to create a new creating SetupIntent in Stripe
    def create(self, request: Request) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            customer = getattr(request._request, "customer", None)
            serializer.context["customer"] = customer
            result = serializer.create(serializer.validated_data)
            return Response(result, status=201)
        except ValidationError:
            return Response({"error": "Invalid input provided"}, status=400)
        except Exception as e:
            logger.exception("Failed to create payment method: %s", e)
            return Response({"error": "An internal error has occurred"}, status=500)

    def update(self, request: Request, pk: "str | None" = None) -> Response:
        customer = getattr(request._request, "customer", None)
        stripe_service = StripeService()
        # The URL id wins. `pk` is a writable serializer field, so spreading request.data
        # over it let a caller authorize against a card they own and then have Stripe
        # modify someone else's.
        serializer = self.get_serializer(data={**request.data, "pk": pk})
        serializer.is_valid(raise_exception=True)
        # Applied to the customer's invoice_settings without ever passing through the
        # `pk` check below, so it needs a check of its own.
        default_payment_method_id = serializer.validated_data.get("default_payment_method_id")
        try:
            owns_payment_method = customer is not None and stripe_service.payment_method_belongs_to(
                pk, customer.remote_customer_id
            )
            if owns_payment_method and default_payment_method_id:
                owns_payment_method = stripe_service.payment_method_belongs_to(
                    default_payment_method_id, customer.remote_customer_id
                )
        except stripe.StripeError as e:
            # A Stripe outage is not evidence the card is missing; 404 here told the
            # caller their payment method had been deleted.
            logger.exception("Payment method ownership check failed: %s", e)
            return Response({"error": "Payment service unavailable"}, status=503)
        if not owns_payment_method:
            return Response({"error": "Payment method not found"}, status=404)
        try:
            customer = getattr(request._request, "customer", None)
            serializer.context["customer"] = customer
            result = serializer.update(serializer.validated_data)
            # A StripeObject is not a dict since stripe-python 15, and the JSON renderer
            # cannot encode it.
            return Response(stripe_dict(result), status=200)
        except Exception as e:
            logger.exception("Failed to update payment method: %s", e)
            return Response({"error": "An internal error has occurred"}, status=500)

    def delete(self, request: Request, pk: "str | None" = None) -> Response:
        customer = getattr(request._request, "customer", None)
        stripe_service = StripeService()
        # The route authorizes the customer; the card id itself is caller-supplied.
        try:
            owns_payment_method = customer is not None and stripe_service.payment_method_belongs_to(
                pk, customer.remote_customer_id
            )
        except stripe.StripeError as e:
            logger.exception("Payment method ownership check failed: %s", e)
            return Response({"error": "Payment service unavailable"}, status=503)
        if not owns_payment_method:
            return Response({"error": "Payment method not found"}, status=404)
        if card_holds_enabled():
            from .holds import payment_method_in_use

            if payment_method_in_use(pk):
                # A scheduled hold would be left with no card to place or charge.
                return Response(
                    {"error": "This card is needed for a booking's payment and can't be removed"},
                    status=409,
                )
        try:
            stripe_service.delete_payment_method(
                pk, customer.remote_customer_id, _query_flag(request, "is_default")
            )
            return Response({}, status=204)
        except Exception as e:
            logger.exception("Failed to delete payment method: %s", e)
            return Response({"error": "An internal error has occurred"}, status=500)


class StripePurchaseViewset(viewsets.GenericViewSet, viewsets.mixins.RetrieveModelMixin):
    """One-time purchases: charge a customer once for products by quantity.

    Registered only when the project configures the purchase models. ``create`` returns
    the purchase as ``pending`` with the ``client_secret`` the browser confirms the
    payment with; the status turns ``paid`` or ``failed`` only by webhook, so the screen
    polls ``retrieve`` (or waits for the project's own notification) for the outcome.
    """

    serializer_class = PurchaseSerializer
    permission_classes = [IsAuthenticated, DRFPurchasePermissions]

    def get_queryset(self) -> "QuerySet":
        from .purchases import get_purchase_model

        return (
            get_purchase_model().objects.select_related("customer").prefetch_related("lines").all()
        )

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        from .purchases import PurchaseCreationError, PurchaseValidationError, create_purchase

        params = PurchaseCreateSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        customer = self._customer_from_entity_id(data["entity_id"])
        # No purchase exists yet, so DRF never runs object permissions on its own: the
        # Customer being billed is what has to be authorized.
        self.check_object_permissions(request, customer)
        try:
            purchase, client_secret = create_purchase(
                customer, data["items"], payment_method_id=data.get("payment_method_id")
            )
        except PurchaseValidationError as e:
            raise ValidationError({e.field: [e.message]})
        except PurchaseCreationError:
            # Logged where it happened; the caller gets a generic message.
            return Response(
                {"non_field_errors": [_("The purchase could not be created. Please try again.")]},
                status=502,
            )
        body = dict(PurchaseSerializer(purchase).data)
        body["client_secret"] = client_secret
        return Response(body, status=201)

    def _customer_from_entity_id(self, entity_id: "str | int | None") -> "BaseCustomer":
        entity_pk = entity_pk_from_id(entity_id)
        customer = Customer.objects.filter(entity_id=entity_pk).first() if entity_pk else None
        if not customer:
            raise NotFound(_("Customer not found"))
        return customer
