import uuid
from unittest.mock import MagicMock, patch

import pytest
import stripe
import swapper
from django.urls import reverse
from rest_framework import status

from baseapp_core.tests.fixtures import Client
from baseapp_core.tests.helpers import responseEquals
from baseapp_payments.tests.factories import CustomerFactory
from baseapp_payments.tests.helpers import stripe_list, stripe_object
from baseapp_profiles.tests.factories import ProfileFactory

pytestmark = pytest.mark.django_db


class TestPaymentMethodListView:
    viewname = "v1:customers-payment-methods"

    def test_anon_user_cannot_list_payment_methods(self, client: Client) -> None:
        response = client.get(reverse(self.viewname, kwargs={"entity_id": 1}))
        responseEquals(response, status.HTTP_401_UNAUTHORIZED)

    @patch("baseapp_payments.views.StripeService.get_customer_payment_methods")
    def test_user_cannot_list_other_customer_payment_methods(
        self, mock_get_customer_payment_methods: MagicMock, user_client: Client
    ) -> None:
        mock_get_customer_payment_methods.return_value = []
        customer = CustomerFactory(entity=ProfileFactory(), remote_customer_id="cus_123")
        response = user_client.get(reverse(self.viewname, kwargs={"entity_id": customer.entity_id}))
        responseEquals(response, status.HTTP_403_FORBIDDEN)

    @patch("baseapp_payments.views.StripeService.retrieve_customer")
    @patch("baseapp_payments.views.StripeService.get_customer_payment_methods")
    def test_user_can_list_self_payment_methods(
        self,
        mock_get_customer_payment_methods: MagicMock,
        mock_retrieve_customer: MagicMock,
        user_client: Client,
    ) -> None:
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        mock_retrieve_customer.return_value = {"id": "cus_123"}
        mock_get_customer_payment_methods.return_value = [{"id": "pm_123"}]
        response = user_client.get(
            reverse(self.viewname, kwargs={"entity_id": customer.entity_id}),
            data={"customer_id": "cus_123"},
        )
        responseEquals(response, status.HTTP_200_OK)
        assert response.json() == [{"id": "pm_123", "is_default": False}]


class TestPaymentMethodUpdateView:
    viewname = "v1:customers-payment-methods"

    def test_anon_user_cannot_create_payment_method(self, client: Client) -> None:
        response = client.put(
            reverse(self.viewname, kwargs={"entity_id": 1, "payment_method_id": "pm_123"})
        )
        responseEquals(response, status.HTTP_401_UNAUTHORIZED)

    @patch("baseapp_payments.views.StripeService.get_customer_payment_methods")
    def test_user_cannot_update_other_customer_payment_method(
        self, mock_get_customer_payment_methods: MagicMock, user_client: Client
    ) -> None:
        mock_get_customer_payment_methods.return_value = []
        customer = CustomerFactory(entity=ProfileFactory(), remote_customer_id="cus_123")
        response = user_client.put(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            )
        )
        responseEquals(response, status.HTTP_403_FORBIDDEN)

    @patch("baseapp_payments.views.StripeService.list_payment_methods")
    @patch("baseapp_payments.views.StripeService.update_customer")
    def test_user_can_update_payment_method(
        self,
        mock_update_customer: MagicMock,
        mock_list_payment_methods: MagicMock,
        user_client: Client,
    ) -> None:
        mock_update_customer.return_value = stripe_object({"id": "cus_123"})
        # pm_456 has to be in the customer's own list: setting it as the invoice default
        # is now checked for ownership, which is what stops a foreign card being used.
        mock_list_payment_methods.return_value = stripe_list([{"id": "pm_123"}, {"id": "pm_456"}])
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.put(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            ),
            data={
                "customer_id": "cus_123",
                "default_payment_method_id": "pm_456",
            },
        )
        responseEquals(response, status.HTTP_200_OK)


class TestPaymentMethodDeleteView:
    viewname = "v1:customers-payment-methods"

    def test_anon_user_cannot_delete_payment_method(self, client: Client) -> None:
        response = client.delete(
            reverse(self.viewname, kwargs={"entity_id": 1, "payment_method_id": "pm_123"})
        )
        responseEquals(response, status.HTTP_401_UNAUTHORIZED)

    @patch("baseapp_payments.views.StripeService.delete_payment_method")
    def test_user_cannot_delete_other_user_payment_method(
        self, mock_delete_payment_method: MagicMock, user_client: Client
    ) -> None:
        mock_delete_payment_method.return_value = {}
        customer = CustomerFactory(entity=ProfileFactory(), remote_customer_id="cus_123")
        response = user_client.delete(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            )
            + "?customer_id=cus_432",
        )
        responseEquals(response, status.HTTP_403_FORBIDDEN)

    @patch("baseapp_payments.views.StripeService.list_payment_methods")
    @patch("baseapp_payments.views.StripeService.retrieve_customer")
    @patch("baseapp_payments.views.StripeService.delete_payment_method")
    def test_user_can_delete_payment_method(
        self,
        mock_delete_payment_method: MagicMock,
        mock_retrieve_customer: MagicMock,
        mock_list_payment_methods: MagicMock,
        user_client: Client,
    ) -> None:
        mock_retrieve_customer.return_value = {"id": "cus_123"}
        mock_delete_payment_method.return_value = {}
        mock_list_payment_methods.return_value = stripe_list([{"id": "pm_123"}])
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.delete(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            )
            + "?customer_id=cus_123",
        )
        responseEquals(response, status.HTTP_204_NO_CONTENT)

    @pytest.mark.parametrize("held", [True, False], ids=["needed_by_a_hold", "free"])
    @patch("baseapp_payments.views.StripeService.list_payment_methods")
    @patch("baseapp_payments.views.StripeService.retrieve_customer")
    @patch("baseapp_payments.views.StripeService.delete_payment_method")
    def test_a_card_a_hold_still_needs_is_not_deleted(
        self,
        mock_delete_payment_method: MagicMock,
        mock_retrieve_customer: MagicMock,
        mock_list_payment_methods: MagicMock,
        user_client: Client,
        held: bool,
    ) -> None:
        """A hold being placed (or scheduled) would be left with no card to place or charge.

        The hold is the unlinked ``pending`` kind, written directly: no target model or
        ``card_hold_factories`` (which needs the test project's target), so this module
        also runs in projects that import it with their own card hold setup."""
        CardHold = swapper.load_model("baseapp_payments", "CardHold")

        mock_retrieve_customer.return_value = {"id": "cus_123"}
        mock_delete_payment_method.return_value = {}
        mock_list_payment_methods.return_value = stripe_list([{"id": "pm_123"}])
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        CardHold.objects.create(
            customer=user_client.user,
            attempt_id=uuid.uuid4(),
            status="pending",
            currency="usd",
            estimated_amount_cents=10_000,
            buffer_percent=0,
            amount_cents=10_000,
            stripe_payment_method_id="pm_123" if held else "pm_other",
        )

        response = user_client.delete(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            )
            + "?customer_id=cus_123",
        )

        if held:
            responseEquals(response, status.HTTP_409_CONFLICT)
            mock_delete_payment_method.assert_not_called()
        else:
            responseEquals(response, status.HTTP_204_NO_CONTENT)
            mock_delete_payment_method.assert_called_once()


class TestPaymentMethodFailures:
    viewname = "v1:customers-payment-methods"

    @patch("baseapp_payments.views.StripeService.get_customer_payment_methods")
    def test_listing_failure_does_not_leak_details(
        self, mock_get_customer_payment_methods: MagicMock, user_client: Client
    ) -> None:
        mock_get_customer_payment_methods.side_effect = Exception("stripe down: sk_test_secret")
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.get(reverse(self.viewname, kwargs={"entity_id": customer.entity_id}))
        responseEquals(response, status.HTTP_500_INTERNAL_SERVER_ERROR)
        assert response.data == {"error": "An internal error has occurred"}

    @patch("baseapp_payments.views.StripeService.create_setup_intent")
    def test_creating_a_setup_intent(
        self, mock_create_setup_intent: MagicMock, user_client: Client
    ) -> None:
        mock_create_setup_intent.return_value = stripe_object(
            {"id": "seti_1", "client_secret": "cs_1"}
        )
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.post(
            reverse(self.viewname, kwargs={"entity_id": customer.entity_id})
        )
        responseEquals(response, status.HTTP_201_CREATED)
        assert response.data["client_secret"] == "cs_1"

    @patch("baseapp_payments.views.StripeService.create_setup_intent")
    def test_setup_intent_failure_does_not_leak_details(
        self, mock_create_setup_intent: MagicMock, user_client: Client
    ) -> None:
        mock_create_setup_intent.side_effect = Exception("stripe down: sk_test_secret")
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.post(
            reverse(self.viewname, kwargs={"entity_id": customer.entity_id})
        )
        assert response.status_code in (400, 500)
        assert "sk_test_secret" not in str(response.data)


class TestPaymentMethodOutageIsNotAMissingCard:
    viewname = "v1:customers-payment-methods"

    @patch("baseapp_payments.views.StripeService.payment_method_belongs_to")
    def test_update_answers_503_when_stripe_is_unreachable(
        self, mock_belongs_to: MagicMock, user_client: Client
    ) -> None:
        mock_belongs_to.side_effect = stripe.APIConnectionError("stripe unreachable")
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.patch(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            ),
            data={"billing_details": {"name": "New Name"}},
        )
        responseEquals(response, status.HTTP_503_SERVICE_UNAVAILABLE)

    @patch("baseapp_payments.views.StripeService.payment_method_belongs_to")
    def test_delete_answers_503_when_stripe_is_unreachable(
        self, mock_belongs_to: MagicMock, user_client: Client
    ) -> None:
        mock_belongs_to.side_effect = stripe.APIConnectionError("stripe unreachable")
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.delete(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            )
            + "?customer_id=cus_123",
        )
        responseEquals(response, status.HTTP_503_SERVICE_UNAVAILABLE)


class TestPaymentMethodUpdateAuthorization:
    """The URL id is what the ownership check sees, so it has to be what Stripe gets."""

    viewname = "v1:customers-payment-methods"

    @patch("baseapp_payments.views.StripeService.payment_method_belongs_to")
    @patch("baseapp_payments.serializers.StripeService.update_payment_method")
    def test_a_pk_in_the_body_cannot_redirect_the_update(
        self, mock_update_payment_method: MagicMock, mock_belongs_to: MagicMock, user_client: Client
    ) -> None:
        mock_belongs_to.return_value = True
        # A return_value is required, not decoration: the branch now answers with what
        # Stripe returned, and rendering a bare MagicMock walks it until the process is
        # OOM-killed.
        mock_update_payment_method.return_value = stripe_object({"id": "pm_mine"})
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.patch(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_mine"},
            ),
            data={"pk": "pm_victim", "billing_details": {"name": "New Name"}},
            format="json",
        )

        responseEquals(response, status.HTTP_200_OK)
        assert mock_update_payment_method.call_args.args[0] == "pm_mine"

    @patch("baseapp_payments.views.StripeService.payment_method_belongs_to")
    def test_a_foreign_default_payment_method_is_rejected(
        self, mock_belongs_to: MagicMock, user_client: Client
    ) -> None:
        """It is written to the customer's invoice_settings without touching the pk path."""
        mock_belongs_to.side_effect = lambda pm_id, _customer_id: pm_id == "pm_mine"
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")
        response = user_client.patch(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_mine"},
            ),
            data={"default_payment_method_id": "pm_victim"},
            format="json",
        )

        responseEquals(response, status.HTTP_404_NOT_FOUND)


class TestPaymentMethodBillingUpdate:
    viewname = "v1:customers-payment-methods"

    @patch("baseapp_payments.views.StripeService.list_payment_methods")
    @patch("baseapp_payments.serializers.StripeService.update_payment_method")
    def test_billing_details_reach_stripe_and_pk_does_not(
        self,
        mock_update_payment_method: MagicMock,
        mock_list_payment_methods: MagicMock,
        user_client: Client,
    ) -> None:
        """`pk` names the card to modify; it is not a Stripe field.

        Forwarding it made Stripe reject the call on an unknown parameter, so every
        billing update was a 500 - and billing_details never arrived at all, because
        the field is declared read_only for the response shape. The previous test
        mocked the service and asserted only the status, which hid both halves.
        """
        mock_list_payment_methods.return_value = stripe_list([{"id": "pm_123"}])
        mock_update_payment_method.return_value = stripe_object({"id": "pm_123"})
        customer = CustomerFactory(entity=user_client.user.profile, remote_customer_id="cus_123")

        response = user_client.put(
            reverse(
                self.viewname,
                kwargs={"entity_id": customer.entity_id, "payment_method_id": "pm_123"},
            ),
            data={"billing_details": {"name": "Ada Lovelace"}},
            content_type="application/json",
        )

        responseEquals(response, status.HTTP_200_OK)
        args, kwargs = mock_update_payment_method.call_args
        assert args[0] == "pm_123"
        assert kwargs["billing_details"] == {"name": "Ada Lovelace"}
        assert "pk" not in kwargs


class TestRawNumericEntityIds:
    """Some raw pks are also valid base64 ("1400") and used to decode to a garbage pk."""

    viewname = "v1:customers-payment-methods"

    @pytest.mark.parametrize("value", ["12", "140", "1400", "1401", 1400])
    def test_a_raw_pk_is_never_decoded(self, value) -> None:
        from baseapp_payments.views import entity_pk_from_id

        assert entity_pk_from_id(value) == value

    def test_an_unreadable_id_is_none(self) -> None:
        from baseapp_payments.views import entity_pk_from_id

        assert entity_pk_from_id("") is None
        assert entity_pk_from_id(None) is None
        assert entity_pk_from_id("not a relay id") is None

    @patch("baseapp_payments.views.StripeService.retrieve_customer")
    @patch("baseapp_payments.views.StripeService.get_customer_payment_methods")
    def test_a_customer_whose_pk_decodes_as_base64_is_found(
        self,
        mock_get_customer_payment_methods: MagicMock,
        mock_retrieve_customer: MagicMock,
        user_client: Client,
    ) -> None:
        mock_get_customer_payment_methods.return_value = []
        mock_retrieve_customer.return_value = {"id": "cus_123", "invoice_settings": {}}
        profile = ProfileFactory(pk=1400, owner=user_client.user)
        user_client.user.profile = profile
        user_client.user.save()
        CustomerFactory(entity=profile, remote_customer_id="cus_123")

        response = user_client.get(reverse(self.viewname, kwargs={"entity_id": 1400}))

        responseEquals(response, status.HTTP_200_OK)
