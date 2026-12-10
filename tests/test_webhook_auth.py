import hashlib
import hmac
import os
import unittest
from unittest.mock import patch

import main


class WebhookSignatureTests(unittest.TestCase):
    def test_missing_secret_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(main._verify_signature(b"{}", None))

    def test_missing_signature_is_rejected(self):
        with patch.dict(os.environ, {"PIPELINE_WEBHOOK_SECRET": "test-secret"}):
            self.assertFalse(main._verify_signature(b"{}", None))

    def test_valid_signature_is_accepted(self):
        body = b'{"source":"test"}'
        secret = "test-secret"
        signature = "sha256=" + hmac.new(
            secret.encode(), body, hashlib.sha256
        ).hexdigest()
        with patch.dict(os.environ, {"PIPELINE_WEBHOOK_SECRET": secret}):
            self.assertTrue(main._verify_signature(body, signature))

    def test_invalid_signature_is_rejected(self):
        with patch.dict(os.environ, {"PIPELINE_WEBHOOK_SECRET": "test-secret"}):
            self.assertFalse(main._verify_signature(b"{}", "sha256=invalid"))


if __name__ == "__main__":
    unittest.main()
