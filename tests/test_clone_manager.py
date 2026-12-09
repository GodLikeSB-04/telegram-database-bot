import os
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet, InvalidToken

import clone_manager


class CloneCryptoTests(unittest.TestCase):
    def test_token_round_trip(self):
        key = Fernet.generate_key().decode()
        with patch.dict(os.environ, {"CLONE_TOKEN_ENCRYPTION_KEY": key}):
            encrypted = clone_manager._encrypt("123456:sample-token-value")
            self.assertNotIn("sample-token-value", encrypted)
            self.assertEqual(clone_manager._decrypt(encrypted), "123456:sample-token-value")

    def test_missing_key_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                clone_manager._fernet()

    def test_invalid_key_fails_closed(self):
        with patch.dict(os.environ, {"CLONE_TOKEN_ENCRYPTION_KEY": "not-a-fernet-key"}):
            with self.assertRaises(RuntimeError):
                clone_manager._fernet()

    def test_webhook_secret_is_stable_and_not_the_token(self):
        key = Fernet.generate_key().decode()
        with patch.dict(os.environ, {"CLONE_TOKEN_ENCRYPTION_KEY": key}):
            encrypted = clone_manager._encrypt("bot-token")
            secret1 = clone_manager._secret_for(encrypted)
            secret2 = clone_manager._secret_for(encrypted)
            self.assertEqual(secret1, secret2)
            self.assertNotEqual(secret1, "bot-token")
            self.assertRegex(secret1, r"^[a-f0-9]{64}$")


if __name__ == "__main__":
    unittest.main()
