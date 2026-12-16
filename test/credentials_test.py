from unittest import IsolatedAsyncioTestCase

import pytest

import openfga_sdk

from openfga_sdk.credentials import (
    CredentialConfiguration,
    Credentials,
    TokenRefreshConfiguration,
)
from openfga_sdk.exceptions import ApiValueError, FgaValidationException


class TestCredentials(IsolatedAsyncioTestCase):
    """Credentials unit test"""

    def setUp(self):
        pass

    def tearDown(self):
        pass

    def test_bad_method(self):
        """
        Check whether assertion is raised if method is not allowed
        """
        credential = Credentials("bad")
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_method_none(self):
        """
        Test credential with method none is valid
        """
        credential = Credentials("none")
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "none")

    def test_method_default(self):
        """
        Test credential with not method is default to none
        """
        credential = Credentials()
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "none")

    def test_configuration_api_token(self):
        """
        Test credential with method api_token and appropriate configuration is valid
        """
        credential = Credentials(
            method="api_token",
            configuration=CredentialConfiguration(api_token="ABCDEFG"),
        )
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "api_token")
        self.assertEqual(credential.configuration.api_token, "ABCDEFG")

    def test_configuration_api_token_missing_configuration(self):
        """
        Test credential with method api_token but configuration is not specified
        """
        credential = Credentials(method="api_token")
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_api_token_missing_token(self):
        """
        Test credential with method api_token but configuration is missing token
        """
        credential = Credentials(
            method="api_token", configuration=CredentialConfiguration()
        )
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_api_token_empty_token(self):
        """
        Test credential with method api_token but configuration has empty token
        """
        credential = Credentials(
            method="api_token", configuration=CredentialConfiguration(api_token="")
        )
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_client_credentials(self):
        """
        Test credential with method client_credentials and appropriate configuration is valid
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "client_credentials")

    def test_configuration_client_credentials_with_scopes_list(self):
        """
        Test credential with method client_credentials and scopes as list is valid
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
                scopes=["read", "write", "admin"],
            ),
        )
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "client_credentials")
        self.assertEqual(credential.configuration.scopes, ["read", "write", "admin"])

    def test_configuration_client_credentials_with_scopes_string(self):
        """
        Test credential with method client_credentials and scopes as string is valid
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
                scopes="read write admin",
            ),
        )
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "client_credentials")
        self.assertEqual(credential.configuration.scopes, "read write admin")

    def test_configuration_client_credentials_missing_config(self):
        """
        Test credential with method client_credentials and configuration is missing
        """
        credential = Credentials(method="client_credentials")
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_client_credentials_missing_client_id(self):
        """
        Test credential with method client_credentials and configuration is missing client id
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_client_credentials_missing_client_secret(self):
        """
        Test credential with method client_credentials and configuration is missing client secret
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                api_issuer="issuer.fga.example",
                api_audience="myaudience",
            ),
        )
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_client_credentials_missing_api_issuer(self):
        """
        Test credential with method client_credentials and configuration is missing api issuer
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_audience="myaudience",
            ),
        )
        with self.assertRaises(openfga_sdk.ApiValueError):
            credential.validate_credentials_config()

    def test_configuration_client_credentials_without_api_audience(self):
        """
        Test credential with method client_credentials and no api_audience is valid
        (audience is optional for standard OAuth2 servers)
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
            ),
        )
        credential.validate_credentials_config()
        self.assertEqual(credential.method, "client_credentials")
        self.assertIsNone(credential.configuration.api_audience)

    def test_configuration_client_credentials_blank_api_audience_normalized(self):
        """
        Test that blank/whitespace api_audience is normalized to None
        (common misconfiguration from env vars like FGA_API_AUDIENCE="")
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="",
            ),
        )
        credential.validate_credentials_config()
        self.assertIsNone(credential.configuration.api_audience)

    def test_configuration_client_credentials_whitespace_api_audience_normalized(self):
        """
        Test that whitespace-only api_audience is normalized to None
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                api_audience="   ",
            ),
        )
        credential.validate_credentials_config()
        self.assertIsNone(credential.configuration.api_audience)

    def test_configuration_client_credentials_blank_scopes_normalized(self):
        """
        Test that blank scopes string is normalized to None
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                scopes="",
            ),
        )
        credential.validate_credentials_config()
        self.assertIsNone(credential.configuration.scopes)

    def test_configuration_client_credentials_whitespace_scopes_normalized(self):
        """
        Test that whitespace-only scopes string is normalized to None
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                scopes="   ",
            ),
        )
        credential.validate_credentials_config()
        self.assertIsNone(credential.configuration.scopes)

    def test_configuration_client_credentials_empty_scopes_list_normalized(self):
        """
        Test that empty scopes list is normalized to None
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                scopes=[],
            ),
        )
        credential.validate_credentials_config()
        self.assertIsNone(credential.configuration.scopes)

    def test_configuration_client_credentials_blank_scopes_list_normalized(self):
        """
        Test that scopes list with only blank strings is normalized to None
        """
        credential = Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="myclientid",
                client_secret="mysecret",
                api_issuer="issuer.fga.example",
                scopes=["", "  "],
            ),
        )
        credential.validate_credentials_config()
        self.assertIsNone(credential.configuration.scopes)


class TestCredentialsIssuer(IsolatedAsyncioTestCase):
    def setUp(self):
        # Setup a basic configuration that can be modified per test case
        self.configuration = CredentialConfiguration(
            api_issuer="https://abc.fga.example"
        )
        self.credentials = Credentials(
            method="client_credentials", configuration=self.configuration
        )

    def test_valid_issuer_https(self):
        # Test a valid HTTPS URL
        self.configuration.api_issuer = "issuer.fga.example	"
        result = self.credentials._parse_issuer(self.configuration.api_issuer)
        self.assertEqual(result, "https://issuer.fga.example/oauth/token")

    def test_valid_issuer_with_oauth_endpoint_https(self):
        # Test a valid HTTPS URL
        self.configuration.api_issuer = "https://abc.fga.example/oauth/token"
        result = self.credentials._parse_issuer(self.configuration.api_issuer)
        self.assertEqual(result, "https://abc.fga.example/oauth/token")

    def test_valid_issuer_with_some_endpoint_https(self):
        # Test a valid HTTPS URL
        self.configuration.api_issuer = "https://abc.fga.example/oauth/some/endpoint"
        result = self.credentials._parse_issuer(self.configuration.api_issuer)
        self.assertEqual(result, "https://abc.fga.example/oauth/some/endpoint")

    def test_valid_issuer_http(self):
        # Test a valid HTTP URL
        self.configuration.api_issuer = "fga.example/some_endpoint"
        result = self.credentials._parse_issuer(self.configuration.api_issuer)
        self.assertEqual(result, "https://fga.example/some_endpoint")

    def test_invalid_issuer_no_scheme(self):
        # Test an issuer URL without a scheme
        self.configuration.api_issuer = (
            "https://issuer.fga.example:8080/some_endpoint	"
        )
        result = self.credentials._parse_issuer(self.configuration.api_issuer)
        self.assertEqual(result, "https://issuer.fga.example:8080/some_endpoint")

    def test_invalid_issuer_bad_scheme(self):
        # Test an issuer with an unsupported scheme
        self.configuration.api_issuer = "ftp://abc.fga.example"
        with self.assertRaises(ApiValueError):
            self.credentials._parse_issuer(self.configuration.api_issuer)

    def test_invalid_issuer_with_port(self):
        # Test an issuer with an unsupported scheme
        self.configuration.api_issuer = "https://issuer.fga.example:8080 "
        result = self.credentials._parse_issuer(self.configuration.api_issuer)
        self.assertEqual(result, "https://issuer.fga.example:8080/oauth/token")


class TestTokenRefreshConfiguration:
    def test_defaults(self):
        cfg = TokenRefreshConfiguration()
        assert cfg.ratio == 0.8
        assert cfg.jitter_ratio == 0.1
        assert cfg.cutoff_in_sec == 60

    @pytest.mark.parametrize("value", [0.5, 0.9, 0.75, 1 - 0.5])
    def test_ratio_accepts(self, value):
        assert TokenRefreshConfiguration(ratio=value).ratio == value

    @pytest.mark.parametrize(
        "value",
        [0.49, 0.91, 0, 1, -1, float("nan"), float("inf"), True, False, "0.8"],
    )
    def test_ratio_rejects(self, value):
        with pytest.raises(FgaValidationException) as exc:
            TokenRefreshConfiguration(ratio=value)
        assert (
            "TokenRefreshConfiguration.ratio must be a number between 0.5 and 0.9"
            in str(exc.value)
        )

    @pytest.mark.parametrize("value", [0, 0.0, 0.4, 0.05])
    def test_jitter_accepts(self, value):
        assert TokenRefreshConfiguration(jitter_ratio=value).jitter_ratio == value

    @pytest.mark.parametrize(
        "value", [-0.01, 0.41, 1, float("nan"), float("inf"), True, False, "0.1"]
    )
    def test_jitter_rejects(self, value):
        with pytest.raises(FgaValidationException) as exc:
            TokenRefreshConfiguration(jitter_ratio=value)
        assert (
            "TokenRefreshConfiguration.jitter_ratio must be a number between 0 and 0.4"
            in str(exc.value)
        )

    @pytest.mark.parametrize("value", [0, 1, 60, 3600])
    def test_cutoff_accepts(self, value):
        assert TokenRefreshConfiguration(cutoff_in_sec=value).cutoff_in_sec == value

    @pytest.mark.parametrize("value", [-1, 60.0, 60.5, True, False, "60"])
    def test_cutoff_rejects(self, value):
        with pytest.raises(FgaValidationException) as exc:
            TokenRefreshConfiguration(cutoff_in_sec=value)
        assert (
            "TokenRefreshConfiguration.cutoff_in_sec must be an integer greater than or equal to 0"
            in str(exc.value)
        )

    def test_none_resets_to_default(self):
        cfg = TokenRefreshConfiguration(ratio=0.6, jitter_ratio=0.2, cutoff_in_sec=5)
        cfg.ratio = None
        cfg.jitter_ratio = None
        cfg.cutoff_in_sec = None
        assert (cfg.ratio, cfg.jitter_ratio, cfg.cutoff_in_sec) == (0.8, 0.1, 60)

    def test_setters_validate_and_keep_old_value(self):
        cfg = TokenRefreshConfiguration(ratio=0.6)
        with pytest.raises(FgaValidationException):
            cfg.ratio = 0.95
        assert cfg.ratio == 0.6

    def test_validate_passes(self):
        TokenRefreshConfiguration(0.5, 0.4, 0).validate()

    @pytest.mark.parametrize("attr", ["_ratio", "_jitter_ratio", "_cutoff_in_sec"])
    def test_validate_rechecks_stored_values(self, attr):
        cfg = TokenRefreshConfiguration()
        setattr(cfg, attr, -5)
        with pytest.raises(FgaValidationException):
            cfg.validate()


class TestCredentialConfigurationTokenRefresh:
    def _credentials(self, refresh):
        return Credentials(
            method="client_credentials",
            configuration=CredentialConfiguration(
                client_id="id",
                client_secret="secret",
                api_issuer="issuer.example.com",
                token_refresh_config=refresh,
            ),
        )

    def test_default_is_none(self):
        assert CredentialConfiguration().token_refresh_config is None

    def test_setter_accepts_config_and_none(self):
        cfg = CredentialConfiguration()
        refresh = TokenRefreshConfiguration()
        cfg.token_refresh_config = refresh
        assert cfg.token_refresh_config is refresh
        cfg.token_refresh_config = None
        assert cfg.token_refresh_config is None

    @pytest.mark.parametrize("value", [{"ratio": 0.8}, 0.8, "x"])
    def test_setter_rejects_other_types(self, value):
        with pytest.raises(FgaValidationException) as exc:
            CredentialConfiguration(token_refresh_config=value)
        assert (
            "CredentialConfiguration.token_refresh_config must be a TokenRefreshConfiguration"
            in str(exc.value)
        )

    def test_validate_credentials_config_checks_refresh_config(self):
        refresh = TokenRefreshConfiguration()
        credentials = self._credentials(refresh)
        credentials.validate_credentials_config()
        refresh._ratio = 0.99
        with pytest.raises(FgaValidationException):
            credentials.validate_credentials_config()

    def test_validate_credentials_config_without_refresh_config(self):
        self._credentials(None).validate_credentials_config()
